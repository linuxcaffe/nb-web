// nb-web main.js — list, preview, editor, today, add, sync

const NbMain = (() => {
    const _t = (key) => NbWeb.t(key);

    let _activeSelector = null;
    let _activeType     = null;   // classify() type of current note
    let _activeFilename = null;   // original filename for raw export
    let _editing        = false;
    // Every {{inline:}} include not yet resolved: a mid-sentence span, or a block placeholder
    // for one alone on its own line (_renderMarkdown). Both are replaced once resolved.
    const _INLINE_PENDING = '.nb-inline-query[data-provider="inline"], .nb-inline-pending[data-query]';
    const _undoBuffer   = {};     // selector → raw content before last edit (level-1 undo)
    let _searchTimer    = null;
    let _lastNotes      = [];       // original load order, for client-side sort
    let _sortMode       = 'default';
    let _defaultSortMode = 'default'; // effective default for the current notebook (set by resetSort)
    let _nbSortMode     = 'active-first';  // sort for Notebooks settings view -- shared with notebooks-page.js via getNbSortMode()
    const _toolbarCache = {};              // { notebook: { ts, notes } }
    const _TOOLBAR_TTL  = 30_000;
    let _foldersFirst   = localStorage.getItem('nb-folders-first') !== 'false';
    let _pinnedSelectors = new Set(JSON.parse(localStorage.getItem('nb-pinned') || '[]'));
    let _activeNote      = null;   // full note object for the currently-open note
    let _listSeq        = 0;        // incremented on every new list request; stale responses are dropped
    const _history      = [];       // back-stack
    const _future       = [];       // forward-stack (cleared on any new navigation)
    const _HISTORY_STORE_KEY = 'nb-nav-history';
    const _HISTORY_MAX  = 200;      // cap per stack so a long session doesn't grow this unbounded
    const _wikilinkCache = new Map(); // selector → resolved title
    const _noteCache     = new Map(); // selector → cached note API response (cache: true frontmatter)
    // Clear a note's cached render and every cached note that {{inline:}}s it: a book is mostly
    // its chapters, so a chapter edit must clear the book too (2026-10-07, books.spec.js; it used
    // to show the old chapter until a page reload). Over-clears on a name match, never under.
    function _bustCache(sel) {
        if (!sel) return;
        _noteCache.delete(sel);
        const rel  = String(sel).split(':').pop();
        const stem = rel.split('/').pop().replace(/\.md$/, '');
        for (const [k, n] of _noteCache) {
            const body = (n && (n.raw || n.body)) || '';
            if (body.includes('{{inline') && (body.includes(rel) || body.includes(stem))) _noteCache.delete(k);
        }
    }
    let _noAutoSelect   = false;     // suppresses renderList auto-select during explicit openNote
    const LAST_NOTE_KEY = 'nb-last-note';   // the note to reopen on a bare load (init)
    let _hashWeWrote    = location.hash;   // the URL hash openNote last set (or the one we loaded with)
    let _listDisplayMode = 'title';  // 'title' | 'filename' — resets on every new fetch
    let _kbPane         = 'list';   // 'list' | 'preview'
    const _pendingDeletes = new Set(); // selectors deleted but possibly not yet gone from server
    // _selectedSelectors/_lastClickedIdx/_isFullscreen privatized into ui-chrome.js
    // (tier 4, 2026-07-08) -- satellite-exclusive, no kernel code touches them.
    let _encPassword    = null;   // session-level openssl password for encrypted notes
    let _encPendingEdit = false;  // open editor immediately after next successful unlock
    let _renderAbort   = new AbortController(); // aborted on every note navigation

    // Chrome-level render progress bar — thin amber strip between toolbar and content.
    // Setting key 'nbRenderBar': 'auto' (default, show when n≥5 inlines), 'always', 'never'.
    const _RenderBar = (() => {
        let _total = 0, _pending = 0, _el = null, _fill = null, _fadeTimer = null;

        function _getEl() {
            if (_el) return _el;
            _el   = document.createElement('div');
            _el.id = 'nb-render-bar';
            _fill = document.createElement('div');
            _fill.id = 'nb-render-bar-fill';
            _el.appendChild(_fill);
            document.getElementById('nb-preview-toolbar')?.after(_el);
            return _el;
        }

        function _setting() { return localStorage.getItem('nbRenderBar') || 'auto'; }

        function start(n) {
            const s = _setting();
            if (s === 'never') return;
            if (s === 'auto' && n < 5) return;
            clearTimeout(_fadeTimer);
            _total = n; _pending = n;
            const bar = _getEl();
            bar.classList.remove('nb-rb-fading', 'nb-rb-done');
            bar.classList.add('nb-rb-active');
            if (_fill) _fill.style.width = '0%';
        }

        function tick() {
            if (!_el?.classList.contains('nb-rb-active')) return;
            _pending = Math.max(0, _pending - 1);
            if (_fill) _fill.style.width =
                (_total > 0 ? ((_total - _pending) / _total) * 100 : 100) + '%';
        }

        function done() {
            if (!_el?.classList.contains('nb-rb-active')) return;
            if (_fill) _fill.style.width = '100%';
            _el.classList.add('nb-rb-done');
            _fadeTimer = setTimeout(() => {
                _el?.classList.add('nb-rb-fading');
                setTimeout(() => {
                    _el?.classList.remove('nb-rb-active', 'nb-rb-done', 'nb-rb-fading');
                }, 500);
            }, 400);
        }

        function reset() {
            clearTimeout(_fadeTimer);
            if (_el) _el.classList.remove('nb-rb-active', 'nb-rb-done', 'nb-rb-fading');
        }

        return { start, tick, done, reset };
    })();

    // Generic async-work counter — every render path calls add(n) to register work
    // and tick() as each item completes, regardless of type (inline includes, test
    // blocks, codeblock renderers, etc.).  Pill shows ⟳ N while anything is pending,
    // flashes ✓ on completion, then hides.  Click forces all pending lazy spans to load.
    const _StatusPill = (() => {
        let _pending = 0, _el = null, _doneTimer = null;
        const _forceCallbacks = [];
        const _idleWaiters = [];

        function _getEl() {
            if (_el) return _el;
            _el = document.createElement('span');
            _el.id = 'nb-render-pill';
            _el.hidden = true;
            _el.title = 'Rendering in progress — click to load everything now';
            _el.style.cursor = 'pointer';
            _el.addEventListener('click', () => { _forceCallbacks.splice(0).forEach(fn => fn()); });
            document.querySelector('.nb-toolbar-left')?.append(_el);
            return _el;
        }

        function _update() {
            const el = _getEl();
            clearTimeout(_doneTimer);
            if (_pending > 0) {
                el.className = '';
                el.textContent = `⟳ ${_pending}`;
                el.hidden = false;
            } else {
                el.textContent = '✓';
                el.className = 'nb-rp-done';
                _doneTimer = setTimeout(() => {
                    if (_el) { _el.hidden = true; _el.className = ''; }
                }, 1400);
                if (_idleWaiters.length) _idleWaiters.splice(0).forEach(fn => fn());
            }
        }

        function add(n) { if (n > 0) { _pending += n; _update(); } }

        function tick() { if (_pending <= 0) return; _pending--; _update(); }

        function registerForce(fn) { _forceCallbacks.push(fn); }

        function forceAll() { _forceCallbacks.splice(0).forEach(fn => fn()); }

        // Resolves the next time _pending returns to 0 (immediately if already 0).
        // Render-cache capture uses this as a "probably settled, go check" trigger --
        // not the authoritative completion signal itself, since _pending can pass
        // through a transient zero between async phases (e.g. inlines done, codeblocks
        // not yet added). Callers must still verify with a structural DOM check before
        // trusting "settled".
        function whenIdle() {
            if (_pending <= 0) return Promise.resolve();
            return new Promise(resolve => _idleWaiters.push(resolve));
        }

        function reset() {
            clearTimeout(_doneTimer);
            _pending = 0;
            _forceCallbacks.length = 0;
            _idleWaiters.length = 0;
            if (_el) { _el.hidden = true; _el.className = ''; }
        }

        return { add, tick, registerForce, forceAll, whenIdle, reset };
    })();

    // Expose so codeblock renderers (loaded after this module) can call add/tick
    NbWeb.statusPill = _StatusPill;

    function _setKbPane(pane) {
        _kbPane = pane;
        document.getElementById('nb-list-pane')?.classList.toggle('kb-focus',    pane === 'list');
        document.getElementById('nb-preview-pane')?.classList.toggle('kb-focus', pane === 'preview');
    }

    // ── Boot ───────────────────────────────────────────────────────

    async function init() {
        // Opened at the bare address (a launcher, tw-web's N key): back to the note open last
        // time, in its notebook, as if the address named it (djp 2026-11-05). An address that
        // names a note wins. Saved where the hash follows the open note (openNote, invariant 30).
        if (!location.hash) {
            let last = '';
            try { last = localStorage.getItem(LAST_NOTE_KEY) || ''; } catch {}
            if (last.includes(':')) {
                history.replaceState(null, '', '#' + encodeURI(last));
                _hashWeWrote = location.hash;
            }
        }
        window.addEventListener('beforeunload', e => {
            if (!_hasUnsaved()) return;
            e.preventDefault();
            e.returnValue = '';   // the browser shows its own "Leave site?" text
        });
        window.addEventListener('focus', _checkOutsideChange);
        document.addEventListener('visibilitychange', () => { if (!document.hidden) _checkOutsideChange(); });
        _loadNavHistory();
        _updateNavBtns();
        await NbNav.init();
        NbSearch.init();
        NbNoteActions.init();
        _bindPreviewActions();
        NbUiChrome.init();
        _bindDropImport();
        NbDragHandles.init();
        const deepLink = location.hash ? decodeURIComponent(location.hash.slice(1)) : null;
        if (deepLink) _noAutoSelect = true;
        await loadNotes();
        _noAutoSelect = false;
        if (deepLink) openNote(deepLink);
        _loadVersion();

        // Manual hash edits / a hash-carrying link opened in an already-loaded tab don't
        // trigger a page reload (same-document navigation), so openNote() alone -- read
        // once at boot above -- never sees them. history.replaceState() above never fires
        // this event, so there's no feedback loop with our own navigation.
        window.addEventListener('hashchange', () => {
            const sel = location.hash ? decodeURIComponent(location.hash.slice(1)) : null;
            if (sel && sel.includes(':') && sel !== _activeSelector) {
                NbNav.followHashNotebook?.();
                openNote(sel);
            } else {
                _hashWeWrote = location.hash;   // nothing to open; not a pending navigation
            }
        });
    }

    async function _loadVersion() {
        try {
            const r = await fetch('/api/version');
            const d = await r.json();
            const el = document.getElementById('nb-menu-build');
            if (el) el.textContent = `${d.started}  ${d.rev}`;
        } catch(_e) {}
    }

    // ── Notes list ─────────────────────────────────────────────────

    function _makePluginBtn(btn, nb, cls, ctx) {
        const el = document.createElement('button');
        el.className = cls;
        el.dataset.pluginBtn = btn.id;
        el.title = btn.title ?? '';
        el.textContent = btn.icon ?? btn.id;
        el.addEventListener('click', () => btn.action(nb, el, ctx));
        return el;
    }

    function _renderPluginButtons(nb) {
        // nav buttons — global, always re-render on notebook switch
        const nav = document.getElementById('nb-cmds-plugins');
        if (nav) {
            nav.querySelectorAll('[data-plugin-btn]').forEach(b => b.remove());
            for (const btn of NbWeb.getNavButtons())
                nav.appendChild(_makePluginBtn(btn, nb, 'nb-cmd nb-cmd-plugin'));
        }
        // list buttons — notebook-specific; pass full notebook object as context
        const listEl = document.getElementById('nb-list-plugin-btns');
        if (listEl) {
            listEl.innerHTML = '';
            const nbObj = NbWeb.notebooks().find(n => n.name === nb);
            for (const btn of NbWeb.getListButtons(nb))
                listEl.appendChild(_makePluginBtn(btn, nb, 'nb-icon-btn nb-list-plugin-btn', nbObj));
            // Auto-inject panel toggle button for any active module with pluginContent
            for (const mod of NbWeb.getPluginContentModules(nb)) {
                const b = document.createElement('button');
                b.className = 'nb-icon-btn nb-list-plugin-btn';
                b.dataset.pluginBtn = 'panel';
                b.dataset.pluginPanelFor = mod.name;
                b.textContent = mod.contentButtonIcon || '⚙';
                b.title = (mod.contentButtonLabel || mod.label || mod.name) + ' panel';
                b.addEventListener('click', () => _togglePluginPanel(mod, nb));
                listEl.appendChild(b);
            }
        }
        // Close any open plugin panel when switching notebooks
        const content = document.getElementById('nb-preview-content');
        if (content?.dataset.pluginPanel) {
            delete content.dataset.pluginPanel;
            content.innerHTML = '';
            document.getElementById('nb-preview-title').textContent = '';
            document.getElementById('nb-preview-actions').hidden = true;
        }
    }

    async function _togglePluginPanel(mod, nb) {
        const content = document.getElementById('nb-preview-content');
        const titleEl = document.getElementById('nb-preview-title');
        const actionsEl = document.getElementById('nb-preview-actions');
        // Toggle off if already showing this module's panel
        if (content.dataset.pluginPanel === mod.name) {
            delete content.dataset.pluginPanel;
            content.innerHTML = '';
            titleEl.textContent = '';
            actionsEl.hidden = true;
            // Restore active button state
            document.querySelectorAll(`[data-plugin-panel-for="${mod.name}"]`)
                .forEach(b => b.classList.remove('nb-active'));
            return;
        }
        // Show panel
        content.dataset.pluginPanel = mod.name;
        titleEl.textContent = mod.contentButtonLabel || mod.label || mod.name;
        actionsEl.hidden = false;
        // Mark button active
        document.querySelectorAll('[data-plugin-panel-for]').forEach(b => b.classList.remove('nb-active'));
        document.querySelectorAll(`[data-plugin-panel-for="${mod.name}"]`)
            .forEach(b => b.classList.add('nb-active'));
        content.innerHTML = '<div style="padding:12px" class="nb-rendered"></div>';
        const el = content.firstElementChild;
        if (mod.requirementCheck) {
            const req = await mod.requirementCheck();
            if (req && !req.ok) {
                await NbWeb.renderRequirementsCard(el, req.markdownFile || req.markdown || '# Requirements not met');
                return;
            }
        }
        mod.pluginContent(el);
    }

    async function loadNotes(typeFilter, statusFilter, tagsFilter) {
        _listDisplayMode = 'title';
        const seq    = ++_listSeq;
        const nb     = NbNav.notebook;
        _renderPluginButtons(nb);
        const folder = NbNav.folder;
        const params = new URLSearchParams({ notebook: nb });
        if (folder)      params.set('folder', folder);
        if (tagsFilter)  params.set('tags', tagsFilter);

        try {
            const r = await fetch('/api/notes?' + params);
            const d = await r.json();
            if (seq !== _listSeq) return;
            let notes = d.notes || [];
            if (_pendingDeletes.size) { notes = notes.filter(n => !_pendingDeletes.has(n.selector)); _pendingDeletes.clear(); }
            if (typeFilter)   notes = notes.filter(n => n.type   === typeFilter.replace('--type ', ''));
            if (statusFilter) notes = notes.filter(n => n.status === statusFilter);
            renderList(notes);
        } catch (e) {
            console.error('loadNotes:', e);
        }
    }

    async function search(query, typeFilter, statusFilter, tagsQuery) {
        if (!query.trim()) { loadNotes(typeFilter, statusFilter); return; }
        _listDisplayMode = 'title';
        const seq    = ++_listSeq;
        const nb     = NbNav.notebook;
        const folder = NbNav.folder;
        const params = new URLSearchParams({ notebook: nb, q: query });
        if (folder)     params.set('folder', folder);
        if (tagsQuery)  params.set('tags', tagsQuery);
        try {
            const r = await fetch('/api/notes?' + params);
            const d = await r.json();
            if (seq !== _listSeq) return;
            let notes = d.notes || [];
            if (_pendingDeletes.size) { notes = notes.filter(n => !_pendingDeletes.has(n.selector)); _pendingDeletes.clear(); }
            if (typeFilter)   notes = notes.filter(n => n.type   === typeFilter.replace('--type ', ''));
            if (statusFilter) notes = notes.filter(n => n.status === statusFilter);
            renderList(notes);
        } catch (e) {
            console.error('search:', e);
        }
    }

    function _setFilterBar(_query) {
        // Output bar is now managed by nav.js / NbNav; no-op here
    }

    function _getSortedNotes(notes) {
        let result = [...notes];
        const byTitle = n => (n.title || n.filename || '').toLowerCase();
        if (_sortMode === 'az')     result.sort((a, b) => byTitle(a).localeCompare(byTitle(b)));
        if (_sortMode === 'za')     result.sort((a, b) => byTitle(b).localeCompare(byTitle(a)));
        // id (index position) is stable across git ops; mtime breaks after git reset.
        // Use id when both items have one (single-notebook), else fall back to mtime.
        const byAge = (a, b) => (a.id && b.id) ? b.id - a.id : (b.mtime || 0) - (a.mtime || 0);
        if (_sortMode === 'newest') result.sort((a, b) =>  byAge(a, b));
        if (_sortMode === 'oldest') result.sort((a, b) => -byAge(a, b));
        // Plugin sort options — checked after built-ins
        if (!['default','az','za','newest','oldest'].includes(_sortMode)) {
            const pluginSort = NbWeb.getSortOptions(NbNav.notebook).find(s => s.id === _sortMode);
            if (pluginSort) result = pluginSort.sort(result);
        }
        // Group: folders → frontmatter-pinned → menu-pinned → rest (stable within each group).
        // A frontmatter pin (pinned: true, or the folder config's pinned: <name>; the server's
        // `pinned` field) lives in the note and is the same in every browser; a menu pin
        // (_pinnedSelectors, localStorage) is per browser. Dashboards are just frontmatter-pinned
        // notes, so a folder's auto-select lands on its dashboard (djp, 2026-10-06).
        const folders  = result.filter(n => n.type === 'folder');
        const fmPinned = result.filter(n => n.type !== 'folder' && n.pinned);
        const pinned   = result.filter(n => n.type !== 'folder' && !n.pinned && _pinnedSelectors.has(n.selector));
        const rest     = result.filter(n => n.type !== 'folder' && !n.pinned && !_pinnedSelectors.has(n.selector));
        result = _foldersFirst ? [...folders, ...fmPinned, ...pinned, ...rest] : [...fmPinned, ...pinned, ...folders, ...rest];
        return result;
    }

    function _updateSortBtn() {
        const btn = document.getElementById('nb-sort-btn');
        if (btn) btn.classList.toggle('nb-sort-active', _sortMode !== _defaultSortMode);
    }

    function resetSort(mode = 'default') {
        _sortMode = _defaultSortMode = mode;
        _updateSortBtn();
    }

    async function _fetchToolbarNotes(nb) {
        const now = Date.now();
        const hit = _toolbarCache[nb];
        if (hit && now - hit.ts < _TOOLBAR_TTL) return hit.notes;
        try {
            const r = await fetch(`/api/toolbar-notes?notebook=${encodeURIComponent(nb)}`);
            if (r.ok) {
                const d = await r.json();
                _toolbarCache[nb] = { ts: now, notes: d.notes || [] };
                return d.notes || [];
            }
        } catch (_) {}
        return [];
    }

    function _normalizeTagColorMap(raw) {
        if (raw && typeof raw === 'object' && !Array.isArray(raw)) return raw;
        const colorMap = {};
        const entries = Array.isArray(raw) ? raw : [raw];
        for (const e of entries) {
            const idx = String(e).indexOf(':');
            if (idx > 0) colorMap[e.slice(0, idx).trim()] = e.slice(idx + 1).trim();
        }
        return colorMap;
    }

    function _matchTagColor(raw, tags) {
        const colorMap = _normalizeTagColorMap(raw);
        for (const tag of (tags || [])) { if (colorMap[tag]) return colorMap[tag]; }
        return null;
    }

    // Plural sibling of _matchTagColor -- for UI that shows a tag color as a
    // stripe (can hold N side-by-side swatches), not as text/accent color
    // (which can only ever be one color). Same raw-shape normalization, same
    // tag-order/first-writer-wins-per-tag semantics, just collecting every
    // distinct match instead of returning on the first one.
    function _matchTagColors(raw, tags) {
        const colorMap = _normalizeTagColorMap(raw);
        const colors = [];
        for (const tag of (tags || [])) {
            const c = colorMap[tag];
            if (c && !colors.includes(c)) colors.push(c);
        }
        return colors;
    }

    function renderList(notes, fromSort = false) {
        if (!fromSort) {
            _lastNotes = notes;
            notes = _getSortedNotes(notes);   // re-apply current sort to new data
        }
        const ul      = document.getElementById('nb-list');
        const empty   = document.getElementById('nb-list-empty');
        const countEl = document.getElementById('nb-count');
        ul.innerHTML  = '';

        if (!notes.length) {
            empty.hidden = false;
            countEl.textContent = '0 items';
            document.getElementById('nb-type-breakdown').textContent = '';
            return;
        }
        empty.hidden = true;
        countEl.textContent = `${notes.length} item${notes.length !== 1 ? 's' : ''}`;

        // type breakdown
        const types = {};
        notes.forEach(n => { types[n.type] = (types[n.type] || 0) + 1; });
        const icons = {note:'📝', bookmark:'🔖', todo:'✔️', folder:'📂', image:'🌄', strip:'🎞️', shot:'🎬', actor:'🧑', location:'📍', day:'📅', resource:'🎁', production:'🎥', topic:'📘', feature:'🎯', doc:'📃', report:'📊', book:'📚', section:'📑', task:'☐'};
        const breakdown = Object.entries(types)
            .filter(([t]) => t in icons && t !== 'note')
            .map(([t,c]) => `${icons[t]}${c}`)
            .join('  ');
        document.getElementById('nb-type-breakdown').textContent = breakdown;

        const _pluginIconFn  = NbWeb.getListItemIcon(NbNav.notebook);
        const _pluginTitleFn = NbWeb.getListTitle(NbNav.notebook);

        // Toolbar shortcut buttons — notebook-wide scan (across all folders)
        const _nb = NbNav.notebook;
        _fetchToolbarNotes(_nb).then(toolbarNotes => {
            const el = document.getElementById('nb-list-plugin-btns');
            if (!el) return;
            el.querySelectorAll('[data-toolbar-shortcut]').forEach(b => b.remove());
            for (const tn of toolbarNotes) {
                const btn = document.createElement('button');
                btn.className = 'nb-icon-btn';
                btn.dataset.toolbarShortcut = '1';
                btn.textContent = tn.toolbar_icon
                               || (_pluginIconFn ? _pluginIconFn(tn) : null)
                               || tn.indicator || '📌';
                btn.title = tn.title || '';
                btn.addEventListener('click', () => openNote(tn.selector));
                el.appendChild(btn);
            }
        });

        // claude_status: -> bar color. Only 3 recognized values get a real
        // color; anything else (including 'initiated', the floor marker
        // _ensure_note_ai_stats_baseline writes, or free text a human
        // types manually) stays grey -- deliberate, not a fallback to fix
        // later. See conversation 2026-07-10: richer values need a real
        // agent lifecycle behind them, not just a word in frontmatter.
        const _CLAUDE_STATUS_COLOR = {
            working: 'var(--yellow)',
            waiting: 'var(--red, #ef4444)',
            done:    'var(--green, #4ade80)',
        };

        notes.forEach(note => {
            const li = document.createElement('li');
            li.className = 'nb-list-item' + (note.type === 'folder' ? ' folder' : '') +
                           (note.selector === _activeSelector ? ' active' : '');
            li.setAttribute('role', 'option');
            li.dataset.selector = note.selector;
            li.dataset.type     = note.type;

            if (note.claude_context != null) {
                const bar = document.createElement('div');
                bar.className = 'nb-list-context-bar';
                bar.style.width = Math.max(0, Math.min(100, note.claude_context)) + '%';
                bar.style.background = _CLAUDE_STATUS_COLOR[note.claude_status] || 'var(--text-dim, #888)';
                bar.title = `${note.claude_context}% context` + (note.claude_status ? ` · ${note.claude_status}` : '');
                li.appendChild(bar);
            }

            const icon = document.createElement('span');
            icon.className = 'nb-list-icon';
            const _isPinned = !!note.pinned || _pinnedSelectors.has(note.selector);
            const _iconTip = { '📌': 'Pinned to top', '📝': 'Note',
                               '○': 'Open todo', '✔': 'Closed todo', '✔️': 'Closed todo',
                               '🔖': 'Bookmark', '🔗': 'Linked file', '🔒': 'Encrypted', '📂': 'Folder',
                               '🌄': 'Image', '🔉': 'Audio', '📹': 'Video',
                               '📖': 'Ebook', '📄': 'Document', '📃': 'Doc', '📚': 'Book', '🗃️': 'Sheet', '🪪': 'Contact',
                               '☐': 'Task: pending', '⏳': 'Task: waiting', '🔁': 'Task: recurring',
                               '☑': 'Task: completed', '✖': 'Task: deleted' };
            const _extIcon = { md:'📝', txt:'📝', markdown:'📝',
                                pdf:'📄', doc:'📄', docx:'📄', odt:'📄', rtf:'📄',
                                png:'🌄', jpg:'🌄', jpeg:'🌄', gif:'🌄', webp:'🌄', svg:'🌄', avif:'🌄',
                                mp3:'🔉', ogg:'🔉', flac:'🔉', m4a:'🔉', wav:'🔉',
                                mp4:'📹', mkv:'📹', webm:'📹', mov:'📹',
                                epub:'📖', mobi:'📖',
                                csv:'🗃️', xlsx:'🗃️', ods:'🗃️',
                                zip:'🗜', tar:'🗜', gz:'🗜',
                                html:'🌐', htm:'🌐' };
            const _ext = (note.filename || '').split('.').pop().toLowerCase();
            const _pluginIcon = _pluginIconFn ? _pluginIconFn(note) : null;
            const _iconChar = _pluginIcon        ? _pluginIcon
                            : _isPinned          ? '📌'
                            : note.indicator     ? note.indicator
                            : note.type === 'bookmark' ? '🔖'
                            : _extIcon[_ext]     ? _extIcon[_ext]
                            : note.type === 'note' ? '📝'
                            : '';
            icon.textContent = _iconChar;
            icon.title = _iconTip[_iconChar] || '';

            const body = document.createElement('div');
            body.className = 'nb-list-body';

            const titleRow = document.createElement('div');
            titleRow.className = 'nb-list-title-row';

            const title = document.createElement('span');
            title.className = 'nb-list-title';
            const _pluginTitle = _pluginTitleFn ? _pluginTitleFn(note) : null;
            title.textContent = _listDisplayMode === 'filename'
                ? note.filename
                : (_pluginTitle ?? note.title ?? note.filename);
            if (note.tag_color) {
                const _tc = _matchTagColor(note.tag_color, note.tags);
                if (_tc) title.style.color = _tc;
            }
            titleRow.appendChild(title);

            if (note.annotation_match) {
                const annBadge = document.createElement('span');
                annBadge.className = 'nb-list-ann-badge';
                annBadge.textContent = '📎';
                annBadge.title = 'Found via annotation';
                titleRow.appendChild(annBadge);
            }

            if (note.id && note.type !== 'folder') {
                const idEl = document.createElement('span');
                idEl.className = 'nb-list-id';
                idEl.textContent = note.id;
                idEl.title = note.selector;
                titleRow.appendChild(idEl);
            }
            body.appendChild(titleRow);

            if (note.grepLines?.length) {
                const ctx = document.createElement('div');
                ctx.className = 'nb-list-grep-ctx';
                note.grepLines.forEach(gl => {
                    const div = document.createElement('div');
                    div.className = 'nb-list-grep-line' + (gl.match ? ' nb-grep-match' : '');
                    div.textContent = gl.text;
                    ctx.appendChild(div);
                });
                body.appendChild(ctx);
            } else {
                const excerptText = _listDisplayMode === 'filename'
                    ? (note.title !== note.filename ? note.title : '')
                    : note.excerpt;
                if (excerptText) {
                    const exc = document.createElement('div');
                    exc.className = 'nb-list-excerpt';
                    exc.textContent = excerptText;
                    body.appendChild(exc);
                }
            }
            if (note.annotation && !note.annotation_match) {
                const annLine = document.createElement('div');
                annLine.className = 'nb-list-ann-line';
                annLine.textContent = note.annotation.split('\n')[0].slice(0, 120);
                body.appendChild(annLine);
            }

            li.appendChild(icon);
            li.appendChild(body);

            if (note.type === 'folder') {
                if (note.locked) {
                    const lockBadge = document.createElement('span');
                    lockBadge.className = 'nb-folder-lock-badge';
                    lockBadge.textContent = '🔒';
                    lockBadge.title = 'Folder locked';
                    li.appendChild(lockBadge);
                }
                const moreBtn = document.createElement('button');
                moreBtn.className = 'nb-folder-more-btn';
                moreBtn.textContent = '⋯';
                moreBtn.title = 'Folder options';
                moreBtn.addEventListener('click', e => {
                    e.stopPropagation();
                    NbDialog.openFolder(note.selector, note.filename, note.locked);
                });
                li.appendChild(moreBtn);

                li.addEventListener('click', e => {
                    if (e.ctrlKey || e.metaKey || e.shiftKey) return;
                    if (NbNav.notebook === '_all' && note.notebook) {
                        NbNav.drillFolderInNotebook(note.notebook, note.filename);
                    } else {
                        NbNav.drillFolder(note.filename);
                    }
                });
            } else {
                li.addEventListener('click', e => {
                    if (e.ctrlKey || e.metaKey) {
                        NbUiChrome.toggleSelection(note.selector, notes.indexOf(note));
                    } else if (e.shiftKey) {
                        NbUiChrome.rangeSelection(notes.indexOf(note), notes);
                    } else {
                        NbUiChrome.clearSelection();
                        NbUiChrome.setSelectionAnchor(notes.indexOf(note));
                        openNote(note.selector);
                    }
                });
            }

            ul.appendChild(li);
        });

        // Auto-select first non-folder when current selection left the list -- unless the URL
        // names a different note: that navigation is pending (its hashchange hasn't run yet)
        // and auto-selecting would open over it and rewrite the URL (found 2026-10-06).
        const _urlPending = location.hash !== _hashWeWrote && decodeURIComponent(location.hash.slice(1)).includes(':');
        if (!fromSort && !_noAutoSelect && !_urlPending) {
            const stillPresent = _activeSelector && notes.some(n => n.selector === _activeSelector);
            if (!stillPresent) {
                const first = notes.find(n => n.type !== 'folder');
                if (first) {
                    openNote(first.selector, true, { autoSelect: true });
                    _setKbPane('list');   // keep keyboard in list so ↑/↓ works immediately
                }
            }
        }
    }

    // ── Open / preview note ────────────────────────────────────────

    // Loading-state placeholder shown while a note's real content is still in flight
    // (fetch miss, or render-cache miss -- see _maybeCaptureRenderCache). _lastNotes
    // (the currently-loaded list) already carries title/excerpt for every note in view,
    // a synchronous zero-cost lookup -- show the real title immediately as actual text
    // rather than throwing that away for generic "Loading…" text, with a few skeleton
    // bars below hinting body content is coming. Falls back to a titleless skeleton for
    // a selector outside the current list view (deep-link on fresh load, wikilink to an
    // unlisted note) -- still better than plain text, just without the free title.
    function _noteLoadingSkeleton(selector) {
        const known = _lastNotes.find(n => n.selector === selector);
        const titleHtml = known?.title
            ? `<div class="nb-skel-real-title">${_esc(known.title)}</div>`
            : '';
        return `<div class="nb-loading-skeleton">${titleHtml}` +
            `<div class="nb-skel-line" style="width:92%"></div>` +
            `<div class="nb-skel-line" style="width:78%"></div>` +
            `<div class="nb-skel-line" style="width:85%"></div>` +
            `<div class="nb-skel-line" style="width:60%"></div></div>`;
    }

    // The one unsaved-changes test (2026-10-14, djp): the editor, the sheet view, csv grids, and
    // any in-note form with its Save lit. openNote asks before leaving; beforeunload (init) warns.
    function _hasUnsaved() {
        return _editing || _sheetDirty || _csvDirty || NbWeb.unsavedForms().length > 0;
    }

    // A change made outside the page (a hook rewriting tw_status after `task done`, an edit on
    // another device, a git pull) reaches the open note when you come back to the tab (M7,
    // nb-web's bug 19, 2026-11-04): refetch, and redraw in place if /api/note's stamp moved.
    // Never over unsaved work (invariant 81) or an open dialog: the next return checks again.
    // Closing the terminal already reopens the note (NbTerminal.close).
    let _outsideChecking = false;   // a focus + visibilitychange pair checks once
    function _modalOpen() {   // a shown one: some (nb-sync-backdrop) stay in the DOM, hidden
        return [...document.querySelectorAll('body > [class*="-overlay"], body > [class*="-backdrop"], '
                                             + '.nb-claude-config-modal, #nb-action-panel')]
            .some(el => !el.hidden && el.getClientRects().length > 0);
    }
    async function _checkOutsideChange() {
        const sel = _activeSelector, stamp = _activeNote?.stamp;
        if (!sel || !stamp || document.hidden || _outsideChecking) return;
        if (_hasUnsaved() || _modalOpen()) return;
        _outsideChecking = true;
        try {
            const r = await fetch('/api/note?selector=' + encodeURIComponent(sel));
            if (!r.ok) return;
            const d = await r.json();
            if (sel !== _activeSelector || !d.stamp || d.stamp === _activeNote?.stamp) return;
            if (_hasUnsaved() || _modalOpen()) return;
            const top = document.getElementById('nb-preview-content')?.scrollTop || 0;
            _bustCache(sel);
            await openNote(sel, false, top ? { restoreScrollTop: top } : {});
            document.dispatchEvent(new CustomEvent('nb-note-changed-outside', { detail: { selector: sel } }));
        } catch { /* offline, or the note went away: the next return checks again */ }
        finally { _outsideChecking = false; }
    }

    // A link to a note this station doesn't have (djp 2026-11-05: a task note made on the phone,
    // followed here before this station had synced). It said "Failed to load note." with the
    // toolbar up, and Edit's Save failed with "unknown error". Now: say so, no toolbar, and offer
    // Sync for its notebook, then try the note again. Not kept as the note to reopen.
    function _showMissingNote(selector, said = '') {
        const content = document.getElementById('nb-preview-content');
        document.getElementById('nb-preview-toolbar').hidden = true;
        try { if (localStorage.getItem(LAST_NOTE_KEY) === selector) localStorage.removeItem(LAST_NOTE_KEY); } catch {}
        const nb = selector.includes(':') ? selector.split(':')[0] : '';
        const canSync = nb && (!window.NbAuth || NbAuth.is('user'));
        content.innerHTML = `<div class="nb-note-missing">
            <h3>This note isn't on this station</h3>
            <p><code>${_esc(selector)}</code> may have been made on another station and not synced
            here yet, or it was moved or deleted.</p>
            ${said ? `<p class="nb-note-missing-said">${_esc(said)}</p>` : ''}
            ${canSync ? `<p><button type="button" class="nb-tool-btn nb-note-missing-sync">Sync ${_esc(nb)}</button></p>` : ''}
        </div>`;
        const btn = content.querySelector('.nb-note-missing-sync');
        btn?.addEventListener('click', async () => {
            btn.disabled = true;
            btn.innerHTML = '<span class="nb-spin"></span> Syncing…';
            const d = await fetch('/api/sync', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                                 body: JSON.stringify({ notebook: nb }) })
                .then(r => r.json()).catch(e => ({ success: false, output: String(e) }));
            if (_activeSelector !== selector) return;               // opened another note meanwhile
            if (!d.success) {
                const why = String(d.output || '').trim().split('\n').pop() || 'unknown error';
                _showMissingNote(selector, `Not synced: ${why}`);
                return;
            }
            _noteCache.delete(selector);
            const r = await fetch('/api/note?selector=' + encodeURIComponent(selector)).catch(() => null);
            if (_activeSelector !== selector) return;
            if (r?.ok) { openNote(selector, false); return; }
            _showMissingNote(selector, "Synced, and it's still not here. Let the other station sync " +
                "first (a phone's m-sync runs every 15 minutes), then Sync again.");
        });
    }

    async function openNote(selector, pushHistory = true, opts = {}) {
        if (_hasUnsaved() && selector !== _activeSelector) {
            if (opts.autoSelect) return;   // renderList auto-select: never disrupt editing
            if (!confirm('Discard unsaved changes?')) return;
            if (_editing) _closeEditor();
            _sheetDirty = false;
            _csvDirty = false;
            NbWeb.unsavedForms().forEach(root => NbWeb.formDirty(root, false));
        }

        // Always update list visual selection — shows where cursor is even when pinned
        document.querySelectorAll('.nb-list-item').forEach(el => {
            el.classList.toggle('active', el.dataset.selector === selector);
        });

        if (pushHistory) {
            const _CMD_PAGES = new Set(['account','plugins','nb-notebooks','templates','contacts']);
            if (_activeSelector && _activeSelector !== selector) {
                _pushCapped(_history, { sel: _activeSelector, scrollTop: document.getElementById('nb-preview-content')?.scrollTop || 0 });
                _future.length = 0;
                _persistNavHistory();
            } else if (!_activeSelector && _CMD_PAGES.has(NbNav.activeCmd)) {
                _pushCapped(_history, { cmd: NbNav.activeCmd });
                _future.length = 0;
                _persistNavHistory();
            }
        }
        _activeSelector = selector;
        _updateNavBtns();
        // Reflect the current note in the address bar so it's copy/bookmark/refresh-able.
        // replaceState (not pushState) deliberately creates no browser history entry --
        // nb-web already has its own back/forward stack (_history/_future, sessionStorage-
        // backed); native browser back/forward stays out of that model's way entirely.
        const _hash = '#' + encodeURI(selector);
        if (location.hash !== _hash) history.replaceState(null, '', _hash);
        _hashWeWrote = location.hash;
        try { localStorage.setItem(LAST_NOTE_KEY, selector); } catch {}
        document.getElementById('nb-pin-indicator').hidden = !_pinnedSelectors.has(selector);

        // Show toolbar, reset TOC bar until note is rendered
        const toolbar = document.getElementById('nb-preview-toolbar');
        toolbar.hidden = false;
        document.getElementById('nb-toc-bar').hidden = true;
        document.getElementById('nb-preview-title').textContent = selector.split(':').pop();

        // Abort any in-flight render from the previous note, then issue a fresh
        // AbortController for this navigation so new fetches can be cancelled later.
        _renderAbort.abort();
        _renderAbort = new AbortController();
        // A newer openNote aborts this signal; nothing below may draw after that (found
        // 2026-10-06: a slow, superseded open -- e.g. the list's auto-select -- drew its note
        // over the one opened after it).
        const _navSignal = _renderAbort.signal;
        _StatusPill.reset();
        _RenderBar.reset();

        // Show spinner while loading (skipped for cached notes)
        const content = document.getElementById('nb-preview-content');
        const _cached = _noteCache.get(selector);
        if (!_cached) content.innerHTML = _noteLoadingSkeleton(selector);

        try {
            let d = _cached;
            if (!d) {
                const r = await fetch('/api/note?selector=' + encodeURIComponent(selector), { signal: _navSignal });
                if (_navSignal.aborted) return;
                if (r.status === 404) { _showMissingNote(selector); return; }
                if (!r.ok) { content.innerHTML = '<div style="padding:40px;color:var(--red)">Failed to load note.</div>'; return; }
                d = await r.json();
                if (_navSignal.aborted) return;
                if (d.meta?.cache) _noteCache.set(selector, d);
            }
            // reload: true — run all regen blocks before rendering so blocks show fresh data
            if (d.meta?.reload) {
                const regenCmds = [...(d.body || '').matchAll(/```hledger\s*\nregen\s+(\S+)/gm)];
                for (const m of regenCmds) {
                    await fetch('/api/hledger/regen', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({notebook: NbNav.notebook, script: m[1]})
                    }).catch(() => null);
                }
                if (_navSignal.aborted) return;
            }
            renderPreview(d);
            if (opts.restoreScrollTop) {
                content.dataset.restoreScrollTop = opts.restoreScrollTop;
                requestAnimationFrame(() => {
                    const target = parseInt(content.dataset.restoreScrollTop || '0', 10);
                    if (target && content.scrollHeight >= target) {
                        content.scrollTop = target;
                        delete content.dataset.restoreScrollTop;
                    }
                    // else: large-note still loading — leave dataset for its render handler
                });
            }
            // A frontmatter pin shows as pinned but is no longer copied into the menu pins
            // (that copy outlived a later unpin in the frontmatter).
            if (d.meta?.pinned) document.getElementById('nb-pin-indicator').hidden = false;
            if (NbDialog.isOpen()) NbDialog.refresh();
        } catch (e) {
            if (e.name === 'AbortError' || _navSignal.aborted) return;   // superseded
            content.innerHTML = `<div style="padding:40px;color:var(--red)">Error: ${_esc(String(e))}</div>`;
        }
    }

    // A help: entry is either a bare topic ("project" -> .lib:help-type-project.md)
    // or a real note selector containing ':' ("Takeout:folder/file.md", fetched as-is).
    // A bare topic tries the type-matched naming form first (help-type-<topic>.md,
    // the same form auto type-derivation uses), then the generic form
    // (help-<topic>.md, for topics never tied to a note type -- "nb", "help") as a
    // fallback -- so a hand-typed bare word ("nb", "hledger") works regardless of
    // which naming convention its file actually uses, without every reference
    // needing to spell out the selector form. A real note selector (contains ':')
    // has nothing to fall back to.
    function _helpCandidatesFor(entry) {
        const s = String(entry || '').trim();
        return s.includes(':') ? [s] : [`.lib:help-type-${s}.md`, `.lib:help-${s}.md`];
    }

    // Help popover — resolves one or more help: entries (see _helpSelectorFor) and
    // renders them near the triggering button, concatenated in order when there's more
    // than one. Moved here from nbweb-specialty.js ("Help Everywhere",
    // claude:nb-web_help-system_design.md) so every note gets a help button via the
    // toolbar's #nb-help-btn, not just specialty-header note types.
    function _showTypeHelp(trigger, topic, note = null) {
        if (trigger._helpPop) {
            trigger._helpPop.remove();
            trigger._helpPop = null;
            trigger.classList.remove('nb-lib-btn-active');
            return;
        }
        trigger.classList.add('nb-lib-btn-active');
        const pop = document.createElement('div');
        pop.className = 'nb-lib-help-pop';
        pop.innerHTML = '<span class="nb-spin">⟳</span>';
        document.body.appendChild(pop);
        const rect = trigger.getBoundingClientRect();
        pop.style.top  = (rect.bottom + 4) + 'px';
        pop.style.left = rect.left + 'px';

        // Placed from scratch each time: below the button, else above it. Runs again whenever
        // an entry opens or closes, since that changes the height (a block's ? can sit at the
        // bottom of the window; found 2026-10-08).
        const reposition = () => {
            pop.style.top  = (rect.bottom + 4) + 'px';
            pop.style.left = rect.left + 'px';
            const pr = pop.getBoundingClientRect();
            if (pr.right > window.innerWidth - 8)
                pop.style.left = Math.max(8, rect.right - pr.width) + 'px';
            if (pr.bottom > window.innerHeight - 8)
                pop.style.top  = Math.max(8, rect.top - pr.height - 4) + 'px';
        };

        (async () => {
            // Sequential, not Promise.all — the bare dev server stalls on bursts of
            // concurrent fetches (see nb-web's verify skill); a help popover is rare
            // enough that a few sequential round-trips cost nothing noticeable.
            // A topic note (topic: + ## Summary, the single-source docs layout) is a
            // collapsible entry, folded to title + caption (djp: start with all folded);
            // open, it shows its Summary. More opens the whole note; Try it, its features: page.
            const topicEntry = d => {
                const summary = d.meta?.topic ? _sliceSection(d.body, 'Summary') : null;
                if (summary == null) return null;
                const det = document.createElement('details');
                det.className = 'nb-help-topic';
                det.dataset.selector = d.selector || '';
                const sum = document.createElement('summary');
                sum.innerHTML = `<strong>${_esc(d.title || d.meta.topic)}</strong>`
                    + (d.meta.caption ? ` <span class="nb-help-caption">${_esc(d.meta.caption)}</span>` : '');
                const body = document.createElement('div');
                body.className = 'nb-help-part';
                body.innerHTML = _renderMarkdown(summary, d.selector || '');
                const links = document.createElement('div');
                links.className = 'nb-help-links';
                const link = (cls, text, sel) => {
                    const a = Object.assign(document.createElement('a'), { className: cls, textContent: text, href: '#' });
                    a.dataset.selector = sel;
                    a.addEventListener('click', e => { e.preventDefault(); dismiss(); openNote(sel); });
                    links.appendChild(a);
                };
                link('nb-help-more', 'More', d.selector);
                if (d.topic_links?.feature) link('nb-help-try', 'Try it', d.topic_links.feature);
                det.append(sum, body, links);
                det.addEventListener('toggle', reposition);
                _enrichRendered(body, d);
                return det;
            };

            const entries = Array.isArray(topic) ? topic : [topic];
            const parts = [];
            // A dashboard with help_for: is a category (2026-10-06, djp): shown as a line of its
            // topics under the header, not as an entry. Basics is one (help_for: type:topic,
            // type:feature in features:basics/basics.md).
            const cats = [];
            for (const entry of entries) {
                if (!entry) continue;
                try {
                    let d = null;
                    for (const sel of _helpCandidatesFor(entry)) {
                        const r = await fetch(`/api/note?selector=${encodeURIComponent(sel)}`);
                        const j = await r.json();
                        if (j.body) { d = j; break; }
                    }
                    if (!d) continue;
                    if ((d.type === 'dashboard' || d.type === 'section') && d.meta?.help_for) {
                        const r = await fetch(`/api/help/category?selector=${encodeURIComponent(d.selector)}`);
                        const c = r.ok ? await r.json() : null;
                        if (c?.topics?.length) cats.push(c);
                        continue;
                    }
                    const det = topicEntry(d);
                    if (det) { parts.push(det); continue; }
                    const wrap = document.createElement('div');
                    wrap.className = 'nb-help-part';
                    wrap.innerHTML = _renderMarkdown(d.body, d.selector || '');
                    _enrichRendered(wrap, d);
                    parts.push(wrap);
                } catch (e) { /* skip this entry, try the rest */ }
            }
            pop.innerHTML = '';
            // help_header: one line of Markdown (wikilinks live) on top of every popover;
            // following one of its links closes the popover.
            if (note?.effective_help_header) {
                const head = document.createElement('div');
                head.className = 'nb-help-header';
                head.innerHTML = _renderMarkdown(note.effective_help_header, note.selector || '');
                _enrichRendered(head, note);
                head.addEventListener('click', e => {
                    if (e.target.closest('a, .nb-wiki-link')) setTimeout(dismiss, 0);
                });
                pop.appendChild(head);
            }
            // Category lines: "Title: topic · topic · …". The title opens the dashboard; a topic
            // opens in place (or adds its entry below the lines).
            let lastLine = null;
            for (const c of cats) {
                const line = document.createElement('div');
                line.className = 'nb-help-category';
                const title = Object.assign(document.createElement('a'), { href: '#', className: 'nb-help-cat-title', textContent: c.title });
                title.title = c.caption || '';
                title.addEventListener('click', e => { e.preventDefault(); dismiss(); openNote(c.selector); });
                line.append(title, ': ');
                c.topics.forEach((t, i) => {
                    if (i) line.append(' · ');
                    const a = Object.assign(document.createElement('a'), { href: '#', className: 'nb-help-cat-topic', textContent: t.label });
                    a.dataset.selector = t.selector;
                    a.addEventListener('click', async e => {
                        e.preventDefault();
                        let det = [...pop.querySelectorAll('details.nb-help-topic')].find(x => x.dataset.selector === t.selector);
                        if (!det) {
                            try {
                                const r = await fetch(`/api/note?selector=${encodeURIComponent(t.selector)}`);
                                det = topicEntry(await r.json());
                            } catch (err) { det = null; }
                            if (!det) return;
                            pop.querySelector('.nb-help-empty')?.remove();
                            (lastLine || line).after(det);
                        }
                        det.open = true;
                        det.scrollIntoView({ block: 'nearest' });
                        reposition();
                    });
                    line.appendChild(a);
                });
                pop.appendChild(line);
                lastLine = line;
            }
            if (!parts.length && !cats.length && (note?.help_empty || !note?.effective_help_header)) {
                pop.insertAdjacentHTML('beforeend', `<em class="nb-help-empty" style="padding:8px;display:block;color:var(--text-muted)">${_esc(note?.help_empty || 'No help available')}</em>`);
            } else {
                parts.forEach((wrap, i) => {
                    if (i > 0) pop.appendChild(Object.assign(document.createElement('hr'), { className: 'nb-help-divider' }));
                    pop.appendChild(wrap);
                });
            }
            reposition();
        })();

        trigger._helpPop = pop;
        const dismiss = () => {
            pop.remove();
            trigger._helpPop = null;
            trigger.classList.remove('nb-lib-btn-active');
            document.removeEventListener('click', outside, true);
        };
        const outside = e => { if (!pop.contains(e.target) && e.target !== trigger) dismiss(); };
        setTimeout(() => document.addEventListener('click', outside, true), 0);
    }

    // A page's own ? (editor, terminal, Notebooks page): the topics whose help_for:
    // names page:<page>, under the current notebook's help_header line. A second click closes.
    // withNote (the editor): the note being edited keeps its own help too, after the page's
    // topics and under its own header, so editing a dotfile still shows the dotfile topics
    // (djp, 2026-10-08; it used to show the editor's topics only).
    async function showPageHelp(trigger, page, opts = {}) {
        return showContextHelp(trigger, `page:${page}`, opts);
    }

    // Any UI context's ? (2026-10-08): page:<name>, block:<lang> (every codeblock header, via
    // _buildBarHeader), key:<frontmatter key>. empty: what to say when nothing matches yet
    // (djp: a placeholder is better than no button).
    async function showContextHelp(trigger, ctx, { withNote = false, empty = '' } = {}) {
        if (trigger._helpPop) { _showTypeHelp(trigger, [], null); return; }
        let topics = [], header = '';
        try {
            const nb = NbNav.notebook && NbNav.notebook !== '_all' ? NbNav.notebook : '';
            const r = await fetch(`/api/help/page?ctx=${encodeURIComponent(ctx)}${nb ? '&notebook=' + encodeURIComponent(nb) : ''}`);
            if (r.ok) { const j = await r.json(); topics = j.topics || []; header = j.help_header || ''; }
        } catch (e) { /* show what we have */ }
        const note = _activeNote || {};
        if (withNote && note.effective_help) {
            const own = Array.isArray(note.effective_help) ? note.effective_help : [note.effective_help];
            topics = [...topics, ...own.filter(t => t && !topics.includes(t))];
            header = note.effective_help_header || header;
        }
        _showTypeHelp(trigger, topics, { ...note, type: 'page', effective_help_header: header, help_empty: empty });
    }

    const _UNEDITABLE_TYPES = ['sheet','image','audio','video','pdf','ebook','document','archive'];

    // Single source of truth for whether #nb-edit-btn is editable right now, and
    // why not if it isn't -- see renderPreview's "── Edit gate ──" section for
    // the four scattered blocks this replaced.
    //
    // Precedence is deliberate, not file-order-accidental: a directory/notebook
    // lock (note.locked, an administrative, coarser-grained lock) outranks a
    // note's own content lock (isLocked, the note's own lock: FM field), which
    // in turn outranks 'in-use' (someone else's active edit session -- see
    // _startEditSession/_stopEditSession). Before this consolidation, a note
    // that was BOTH dir-locked and content-locked showed an Unlock button
    // (inserted by the content-lock block) *and* a lock badge (inserted by the
    // directory-lock block) at the same time, purely because the directory-lock
    // block happened to run later in the function and never cleaned up what the
    // content-lock block had already inserted -- not a considered choice, just
    // accidental ordering. This is the one real behavior difference from the
    // old scattered version.
    //
    // 'in-use' is advisory only, never a hard block -- it disables Edit with an
    // explanation, but always pairs with an "Edit anyway" escape hatch (see the
    // 'in-use' render branch below). A bare disable-with-no-recourse would
    // recreate exactly the stuck-lock problem this design was chosen to avoid:
    // a crashed tab's session outlives the tab for up to _EDIT_SESSION_TTL
    // (server-side) with no way for anyone else to work around it in the
    // meantime.
    function _computeEditGate(note, isLocked) {
        if (_UNEDITABLE_TYPES.includes(note.type)) return { state: 'unsupported' };
        if (note.locked) return { state: 'dir-locked', reason: note.lock_reason };
        if (isLocked) return { state: 'content-locked' };
        const _me = window.NbUser?.username;
        if (note.editing_by && note.editing_by !== _me) {
            return { state: 'in-use', by: note.editing_by, displayName: note.editing_display_name || note.editing_by, since: note.editing_since };
        }
        return { state: 'editable', hasSoftLock: note.meta != null && 'lock' in note.meta };
    }

    // ── Edit-session heartbeat ──────────────────────────────────────────
    // Registers/renews the caller as the active editor of `sel` on the server
    // (advisory only -- see _computeEditGate's 'in-use' comment above) so
    // other viewers see a live "in use" state while an editor is genuinely
    // open. A missed _stopEditSession (crashed tab, closed browser) is fine
    // -- the server-side TTL expires it on its own; no unload handler needed.
    const _EDIT_HEARTBEAT_MS = 30000;
    let _editSessionTimer = null;

    function _startEditSession(sel) {
        _stopEditSession();  // never run two heartbeats at once
        const beat = () => fetch('/api/note/edit-session', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ selector: sel }),
        }).catch(() => {});
        beat();
        _editSessionTimer = setInterval(beat, _EDIT_HEARTBEAT_MS);
    }

    function _stopEditSession(sel) {
        if (_editSessionTimer) { clearInterval(_editSessionTimer); _editSessionTimer = null; }
        if (sel) {
            fetch('/api/note/edit-session', {
                method: 'DELETE',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ selector: sel }),
            }).catch(() => {});
        }
    }

    // " (started 4 min ago)" -- suffix form so a caller can splice it straight
    // onto a sentence; empty string (not "just now") when there's nothing
    // sensible to report, so a missing/invalid timestamp degrades to no
    // parenthetical rather than a bogus one.
    function _relTimeAgo(unixSeconds) {
        if (!unixSeconds) return '';
        const mins = Math.round((Date.now() / 1000 - unixSeconds) / 60);
        if (mins < 1)  return ' (started just now)';
        if (mins === 1) return ' (started 1 min ago)';
        if (mins < 60) return ` (started ${mins} min ago)`;
        const hrs = Math.round(mins / 60);
        return hrs === 1 ? ' (started 1 hour ago)' : ` (started ${hrs} hours ago)`;
    }

    async function renderPreview(note) {
        _activeNote     = note;
        _activeType     = note.type;
        _activeFilename = note.filename;
        const content = document.getElementById('nb-preview-content');
        // Clear plugin panel state — note click dismisses any open panel
        if (content.dataset.pluginPanel) {
            delete content.dataset.pluginPanel;
            document.querySelectorAll('[data-plugin-panel-for]').forEach(b => b.classList.remove('nb-active'));
        }
        document.getElementById('nb-preview-title').textContent = note.title || note.filename;
        document.getElementById('nb-done-bar')?.remove();
        document.getElementById('nb-preview-actions').hidden = false;

        // The note's own lock: FM field (toggled via /api/cine/lock, e.g. by the
        // Lock/Unlock button below) is a *different* signal from note.locked
        // (a folder-level .nb-lock marker file, _find_nb_lock() in app.py) --
        // computed once, up here, so both the Edit button (below) and the
        // fm-edit (FM) button respect it. Previously only Edit did, so a
        // locked note's frontmatter could still be edited via fm-edit -- found
        // live 2026-08-10 on a real type:production note.
        const _isLocked = /^(yes|on|true|1)$/i.test(String(note.meta?.lock ?? ''));

        const doneBtn    = document.getElementById('nb-done-btn');
        const fmEditBtn = document.getElementById('nb-fm-edit-btn');
        const openExtBtn = document.getElementById('nb-open-ext-btn');
        if (doneBtn) doneBtn.hidden = !(note.type === 'todo' && note.status === 'open');
        // Edit button's own hidden/sibling-button state is decided in one place,
        // "── Edit gate ──" below, alongside the other three conditions that used
        // to each independently fetch and mutate #nb-edit-btn.
        if (fmEditBtn) {
            const hasMeta = note.meta && Object.keys(note.meta).length > 0;
            fmEditBtn.hidden   = !hasMeta || !!note.locked || _isLocked;
            fmEditBtn.classList.remove('nb-active');
            fmEditBtn.onclick  = () => _toggleFmEditPanel(note, fmEditBtn);
            // Close panel when navigating to a new note
            const panel = document.getElementById('nb-fm-edit-panel');
            if (panel) panel.hidden = true;
        }

        // "Open externally" button — shown for types that benefit from a desktop app
        const _mediaTypes = new Set(['image','audio','video','pdf','ebook','document','archive','html','file','encrypted']);
        if (openExtBtn) {
            openExtBtn.hidden = !_mediaTypes.has(note.type);
            openExtBtn.onclick = async () => {
                openExtBtn.textContent = '…'; openExtBtn.disabled = true;
                try {
                    await fetch('/api/open', { method: 'POST',
                        headers: {'Content-Type':'application/json'},
                        body: JSON.stringify({ selector: note.selector }) });
                } finally { openExtBtn.textContent = _t('btn_open'); openExtBtn.disabled = false; }
            };
        }

        // Help popover trigger — always-visible far-right toolbar button ("Help
        // Everywhere"), driven by the cascaded effective_help value rather than a
        // note's own meta.help directly. See claude:nb-web_help-system_design.md.
        const helpBtn = document.getElementById('nb-help-btn');
        if (helpBtn) {
            const helpTopic = note.effective_help || '';
            const hasHelp   = Array.isArray(helpTopic) ? helpTopic.length > 0 : !!helpTopic;
            // A help_header: line alone is enough: every note then has a ? to fall back on.
            helpBtn.hidden = !hasHelp && !note.effective_help_header;
            helpBtn.dataset.helpTopic = Array.isArray(helpTopic) ? helpTopic.join(', ') : helpTopic;
            helpBtn.onclick = () => _showTypeHelp(helpBtn, helpTopic, note);
        }

        // Hide embedded-block Save button on every navigation
        const _ssb = document.getElementById('nb-sheet-save-btn');
        if (_ssb) { _ssb.hidden = true; _ssb.onclick = null; }

        // Clean up sheet UI when navigating away from a sheet
        if (note.type !== 'sheet' && _sheetInstance) {
            _sheetInstance   = null;
            _sheetHeaderMode = false;
            _sheetHeaderRow  = null;
            _sheetDirty      = false;
            const editorWrap = document.getElementById('nb-editor-wrap');
            editorWrap.hidden = true;
            editorWrap.classList.remove('nb-toolbar-only');
            document.getElementById('nb-editor').hidden = false;
            const sb = document.getElementById('nb-save-btn');
            if (sb) sb.onclick = null;
            const headerLabel = document.getElementById('nb-sheet-header-label');
            if (headerLabel) headerLabel.hidden = true;
        }

        const ref = document.getElementById('nb-preview-ref');
        if (ref) {
            ref.textContent = note.notebook ? `${note.notebook}:${note.id ?? '?'}` : '';
            ref.title = note.notebook ? `Go to ${note.notebook} notebook` : '';
            ref.style.cursor = note.notebook ? 'pointer' : 'default';
            ref.onclick = note.notebook ? () => NbNav.switchNotebook(note.notebook) : null;
        }

        const fileUrl = `/api/file?selector=${encodeURIComponent(note.selector)}`;
        let html = '';

        // ── Renderer style toggle ──────────────────────────────────────────
        const _rEl     = document.getElementById('nb-preview-renderers');
        if (_rEl) _rEl.innerHTML = '';
        await NbWeb.loadNotebookConfig(note.notebook);   // prime cache; no-op on hit
        const _renderers  = NbWeb.getPreviewRenderers(note.notebook, note);
        const _modeKey    = `nb-render-mode:${note.notebook}`;
        const _activeId   = _renderers.length > 1
            ? (localStorage.getItem(_modeKey) || _renderers[0].id)
            : (_renderers[0]?.id ?? '');
        const _activeRend = _renderers.find(r => r.id === _activeId) ?? _renderers[0] ?? null;
        if (_renderers.length > 1 && _rEl) {
            for (const r of _renderers) {
                const btn = document.createElement('button');
                btn.className = 'nb-tool-btn' + (r.id === _activeId ? ' nb-active' : '');
                btn.title = r.label;  btn.textContent = r.icon;
                btn.addEventListener('click', () => {
                    localStorage.setItem(_modeKey, r.id);
                    renderPreview(note);
                });
                _rEl.appendChild(btn);
            }
        }
        const _pluginRaw  = _activeRend
            ? _activeRend.render(note)
            : (NbWeb.getPreviewRenderer(note.notebook)?.(note) ?? null);
        const _pluginHtml = (_pluginRaw instanceof Promise) ? await _pluginRaw : _pluginRaw;

        // Check-script output (check:/check_add: FM cascade) -- computed once here so
        // every branch below that reaches the shared render step gets identical,
        // cascade-consistent check rendering, spliced in at the same relative
        // position (after any FM-fallback table, before type-specific content) the
        // generic-fallback branch already used before this fix. No-op (empty string)
        // when no check config resolves for this note -- zero behavior change for
        // notes that don't opt in. See claude:mainjs-check-cascade-fix.md.
        // Still excluded (early-return branches below never reach this variable,
        // pre-existing, not new): pdf, code/timedot, html, ebook/document, archive,
        // sheet, encrypted, and the large-note /api/render path.
        const _checkPrefix = _virtualTestPrefix(note);
        // Checks from frontmatter/config: marked so the check pass sends them to the badge; a check
        // block written in the body warns in place instead (djp, 2026-10-07; check-placement.spec.js)
        const _checkHtml   = _checkPrefix
            ? _renderMarkdown(_checkPrefix, note.selector).replace(/<div class="nb-test-block/g, '<div data-check-ambient="1" class="nb-test-block')
            : '';

        // Stamp lock state on the content pane so codeblock renderers can read it
        const _contentPane = document.getElementById('nb-preview-content');
        if (_contentPane) _contentPane.dataset.noteLocked = _isLocked ? 'true' : '';

        // ── Edit gate ────────────────────────────────────────────────────
        // Single source of truth for #nb-edit-btn's state -- replaces four
        // independently-scattered blocks (type gate, content lock/_isLocked,
        // soft-lock, directory lock/note.locked) that each re-fetched the
        // button and decided hidden/sibling-button on their own, with no
        // explicit precedence between them. See _computeEditGate's own
        // comment for the one real behavior difference this introduces.
        ['nb-unlock-btn', 'nb-relock-btn', 'nb-lock-badge', 'nb-dir-lock-indicator', 'nb-edit-anyway-btn'].forEach(id => document.getElementById(id)?.remove());

        const _gate      = _computeEditGate(note, _isLocked);
        const _editBtn   = document.getElementById('nb-edit-btn');
        const _deleteBtn = document.getElementById('nb-delete-btn');

        if (_editBtn) {
            _editBtn.hidden   = ['unsupported', 'dir-locked', 'content-locked'].includes(_gate.state);
            _editBtn.disabled = _gate.state === 'in-use';
            _editBtn.title    = _gate.state === 'in-use'
                ? `${_gate.displayName} is editing this note${_relTimeAgo(_gate.since)}`
                : '';
        }
        // the server refuses deleting a locked note too (invariant 76)
        if (_deleteBtn) _deleteBtn.hidden = ['dir-locked', 'content-locked'].includes(_gate.state);
        // who may lock or unlock here: lock_level:, default admin (invariant 76); anyone else
        // sees the lock, no control
        const _canUnlock = !!note.can_lock;

        if (_gate.state === 'content-locked' && _editBtn && !_canUnlock) {
            const badge = document.createElement('span');
            badge.id          = 'nb-lock-badge';
            badge.className   = 'nb-tool-btn';
            badge.textContent = '🔒';
            badge.title       = 'Locked (lock: yes)';
            _editBtn.insertAdjacentElement('afterend', badge);
        } else if (_gate.state === 'content-locked' && _editBtn) {
            const unlockBtn = document.createElement('button');
            unlockBtn.id        = 'nb-unlock-btn';
            unlockBtn.className = 'nb-tool-btn';
            unlockBtn.title     = _t('tip_unlock_note');
            unlockBtn.textContent = '🔒 ' + _t('btn_unlock');
            unlockBtn.addEventListener('click', async () => {
                unlockBtn.disabled = true; unlockBtn.textContent = '…';
                try {
                    await fetch('/api/cine/lock', {
                        method:  'POST',
                        headers: {'Content-Type': 'application/json'},
                        body:    JSON.stringify({ selector: note.selector, locked: false }),
                    });
                    _bustCache(note.selector);
                    await openNote(note.selector);
                } finally {
                    unlockBtn.disabled = false;
                }
            });
            _editBtn.insertAdjacentElement('afterend', unlockBtn);
        } else if (_gate.state === 'editable' && _gate.hasSoftLock && _editBtn && _canUnlock) {
            // Re-lock button — shown when lock: key exists in meta but value is cleared
            const relockBtn = document.createElement('button');
            relockBtn.id        = 'nb-relock-btn';
            relockBtn.className = 'nb-tool-btn';
            relockBtn.title     = _t('tip_lock_note');
            relockBtn.textContent = '🔒';
            relockBtn.addEventListener('click', async () => {
                relockBtn.disabled = true;
                try {
                    await fetch('/api/cine/lock', {
                        method:  'POST',
                        headers: {'Content-Type': 'application/json'},
                        body:    JSON.stringify({ selector: note.selector, locked: true }),
                    });
                    _bustCache(note.selector);
                    await openNote(note.selector);
                } finally {
                    relockBtn.disabled = false;
                }
            });
            _editBtn.insertAdjacentElement('beforebegin', relockBtn);
        } else if (_gate.state === 'dir-locked') {
            const lockInd = document.createElement('span');
            lockInd.id = 'nb-dir-lock-indicator';
            lockInd.textContent = '🔒';
            lockInd.style.cssText = 'font-size:13px;cursor:default;opacity:0.75;user-select:none';
            lockInd.title = _gate.reason ? `Locked: ${_gate.reason}` : 'Read-only — locked by folder or notebook lock';
            const pinInd = document.getElementById('nb-pin-indicator');
            if (pinInd) pinInd.insertAdjacentElement('beforebegin', lockInd);
            else document.getElementById('nb-preview-actions')?.prepend(lockInd);
        } else if (_gate.state === 'in-use' && _editBtn) {
            // Advisory only -- always paired with an escape hatch. Disabling
            // Edit outright with no way through would recreate the stuck-lock
            // problem a real checkout lock has (crashed tab, forgotten-open
            // tab); "Edit anyway" just opens the editor normally, which
            // registers the clicker as the new active editor (see
            // _startEditSession) -- same as if nobody had it open at all.
            const anywayBtn = document.createElement('button');
            anywayBtn.id        = 'nb-edit-anyway-btn';
            anywayBtn.className = 'nb-tool-btn nb-edit-anyway';
            anywayBtn.textContent = _t('btn_edit_anyway');
            anywayBtn.title     = _editBtn.title;
            anywayBtn.addEventListener('click', () => _openEditor(note.selector));
            _editBtn.insertAdjacentElement('afterend', anywayBtn);
        }

        if (note.type === 'image') {
            html = _checkHtml + `<div style="text-align:center"><img src="${fileUrl}" class="nb-img-preview" alt="${_esc(note.title)}"></div>`;
        } else if (note.type === 'audio') {
            html = _checkHtml + `<div class="nb-audio-wrap">
                      <div style="font-size:1.1em;font-weight:600">${_esc(note.title)}</div>
                      <audio controls class="nb-audio-player"><source src="${fileUrl}"></audio>
                    </div>`;
        } else if (note.type === 'video') {
            const ext = (note.filename || '').split('.').pop().toLowerCase();
            if (['mp4','webm'].includes(ext)) {
                html = _checkHtml + `<div style="text-align:center"><video controls class="nb-video-player"><source src="${fileUrl}"></video></div>`;
            } else {
                html = _checkHtml + `<div class="nb-media-card">
                          <span class="nb-media-icon">📹</span>
                          <span class="nb-media-name">${_esc(note.filename)}</span>
                          <span class="nb-media-hint">${_esc(ext.toUpperCase())} — use ↗ Open to play</span>
                        </div>`;
            }
        } else if (note.type === 'pdf') {
            content.innerHTML = `<embed src="${fileUrl}" type="application/pdf" class="nb-pdf-embed">`;
            _appendAnnotation(content, note);
            return;
        } else if (note.type === 'code' || note.type === 'timedot') {
            const ext  = (note.filename || '').split('.').pop().toLowerCase();
            const _langMap = {
                sh:'bash', bash:'bash', zsh:'bash', fish:'bash',
                journal:'ledger', ledger:'ledger', hledger:'ledger', timedot:'ledger',
                hs:'haskell', lhs:'haskell',
                py:'python', pyw:'python',
                js:'javascript', mjs:'javascript', cjs:'javascript',
                ts:'javascript', tsx:'javascript', jsx:'javascript',
                html:'markup', htm:'markup', xml:'markup', svg:'markup',
                css:'css', scss:'css', less:'css',
                json:'json', jsonc:'json',
                sql:'sql',
                yaml:'yaml', yml:'yaml',
                c:'c', h:'c',
                cpp:'cpp', cc:'cpp', cxx:'cpp', hpp:'cpp', hxx:'cpp',
                rs:'rust',
                toml:'toml',
            };
            const lang = _langMap[ext] || 'plaintext';

            const _showCodeSource = () => {
                // Show plain text immediately so the file is readable without waiting for Prism
                content.innerHTML = `<div class="nb-rendered"><pre class="nb-code-preview language-${lang}"><code class="language-${lang}">${_esc(note.body || '')}</code></pre></div>`;
                if (lang === 'ledger') _addIncludeLinks(content, note);
                _appendAnnotation(content, note);
                if (typeof Prism !== 'undefined') {
                    const codeEl = content.querySelector('code');
                    _StatusPill.add(1);
                    const _sched = typeof requestIdleCallback !== 'undefined'
                        ? cb => requestIdleCallback(cb, { timeout: 2000 })
                        : cb => setTimeout(cb, 0);
                    _sched(() => {
                        if (codeEl) {
                            const grammar = Prism.languages[lang] || Prism.languages.plaintext;
                            codeEl.innerHTML = Prism.highlight(note.body || '', grammar, lang);
                            if (lang === 'ledger') _addIncludeLinks(content, note);
                        }
                        _StatusPill.tick();
                    });
                }
            };

            // View-mode toggle: some extensions have a second, equally legitimate view
            // (raw source vs. rendered) alongside the Prism source view above. Default
            // differs per extension -- svg is almost always opened to be *seen*, html/json
            // are almost always opened to be *read/authored* -- so only the non-default
            // view is ever fetched/built on demand, never both up front.
            const _codeViewModes = {
                svg:   { label: 'Source',   icon: '&lt;/&gt;', default: 'rendered' },
                html:  { label: 'Rendered', icon: '▣',         default: 'source' },
                htm:   { label: 'Rendered', icon: '▣',         default: 'source' },
                json:  { label: 'Tree',     icon: '▤',         default: 'source' },
                jsonc: { label: 'Tree',     icon: '▤',         default: 'source' },
            };
            const _viewMode = _codeViewModes[ext];

            const _showCodeRendered = async () => {
                if (ext === 'svg') {
                    content.innerHTML = `<div class="nb-rendered" style="text-align:center"><img src="${fileUrl}" class="nb-img-preview" alt="${_esc(note.title)}"></div>`;
                    _appendAnnotation(content, note);
                    return;
                }
                if (ext === 'html' || ext === 'htm') {
                    content.innerHTML = '<div style="padding:40px;color:var(--text-muted)">Loading…</div>';
                    try {
                        const r = await fetch(`/api/preview?selector=${encodeURIComponent(note.selector)}`);
                        const d = await r.json();
                        content.innerHTML = d.html
                            ? `<div class="nb-rendered nb-converted">${d.html}</div>`
                            : `<div style="padding:40px;color:var(--red)">${_esc(d.error || 'Cannot render')}</div>`;
                    } catch (e) {
                        content.innerHTML = `<div style="padding:40px;color:var(--red)">${_esc(String(e))}</div>`;
                    }
                    _appendAnnotation(content, note);
                    return;
                }
                if (ext === 'json' || ext === 'jsonc') {
                    try {
                        const data = JSON.parse(note.body || 'null');
                        content.innerHTML = `<div class="nb-rendered"><div class="nb-json-tree">${_buildJsonTree(data)}</div></div>`;
                    } catch (e) {
                        content.innerHTML = `<div style="padding:40px;color:var(--red)">Invalid JSON: ${_esc(String(e))}</div>`;
                    }
                    _appendAnnotation(content, note);
                }
            };

            if (_viewMode) {
                let mode = _viewMode.default;
                const _rEl = document.getElementById('nb-preview-renderers');
                if (_rEl) {
                    const btn = document.createElement('button');
                    btn.className = 'nb-tool-btn';
                    btn.title = mode === 'source' ? `View ${_viewMode.label}` : 'View source';
                    btn.innerHTML = _viewMode.icon;
                    btn.addEventListener('click', () => {
                        mode = mode === 'source' ? 'rendered' : 'source';
                        btn.title = mode === 'source' ? `View ${_viewMode.label}` : 'View source';
                        btn.classList.toggle('nb-active', mode !== _viewMode.default);
                        if (mode === 'source') _showCodeSource(); else _showCodeRendered();
                    });
                    _rEl.appendChild(btn);
                }
                if (mode === 'source') _showCodeSource(); else _showCodeRendered();
            } else {
                _showCodeSource();
            }
            return;
        } else if (_pluginHtml !== null) {
            html = (note.meta ? _renderFmFallback(note.meta) : '') + _checkHtml + _pluginHtml;
        } else if (note.type === 'sheet') {
            content.innerHTML = '<div class="nb-rendered"><div id="nb-sheet-host"></div></div>';
            _renderSheet(note);
            return;
        } else if (note.type === 'bookmark') {
            html = _checkHtml + _renderBookmark(note);
        } else if (note.type === 'todo') {
            html = _checkHtml + _renderTodo(note);
        } else if (note.type === 'html') {
            content.innerHTML = '<div style="padding:40px;color:var(--text-muted)">Loading…</div>';
            fetch(`/api/preview?selector=${encodeURIComponent(note.selector)}`)
                .then(r => r.json())
                .then(d => {
                    if (d.html) content.innerHTML = `<div class="nb-rendered nb-converted">${d.html}</div>`;
                    else content.innerHTML = `<div style="padding:40px;color:var(--red)">${_esc(d.error || 'Cannot preview')}</div>`;
                    _appendAnnotation(content, note);
                });
            return;
        } else if (note.type === 'ebook' || note.type === 'document') {
            content.innerHTML = '<div style="padding:40px;color:var(--text-muted)">Converting…</div>';
            fetch(`/api/preview?selector=${encodeURIComponent(note.selector)}`)
                .then(r => r.json())
                .then(d => {
                    if (d.type === 'html')    content.innerHTML = `<div class="nb-rendered nb-converted">${d.html}</div>`;
                    else if (d.type === 'unavailable')
                        content.innerHTML = `<div class="nb-media-card">
                            <span class="nb-media-icon">${note.type === 'ebook' ? '📖' : '📄'}</span>
                            <span class="nb-media-name">${_esc(note.filename)}</span>
                            <span class="nb-media-hint">${_esc(d.error)} — use ↗ Open</span>
                          </div>`;
                    else content.innerHTML = `<pre class="nb-archive-listing">${_esc(d.text || d.error || '')}</pre>`;
                    _appendAnnotation(content, note);
                });
            return;
        } else if (note.type === 'archive') {
            content.innerHTML = '<div style="padding:40px;color:var(--text-muted)">Reading archive…</div>';
            fetch(`/api/preview?selector=${encodeURIComponent(note.selector)}`)
                .then(r => r.json())
                .then(d => {
                    const listing = d.text || d.error || '';
                    const count = listing.split('\n').filter(Boolean).length;
                    content.innerHTML = `<div style="padding:24px 32px">
                        <div style="margin-bottom:12px;color:var(--text-muted);font-size:0.85em">📦 ${_esc(note.filename)} — ${count} item${count !== 1 ? 's' : ''}</div>
                        <pre class="nb-archive-listing">${_esc(listing)}</pre></div>`;
                    _appendAnnotation(content, note);
                });
            return;
        } else if (note.type === 'encrypted') {
            if (_encPassword) {
                _decryptAndRender(note, content);
            } else {
                content.innerHTML = `
                    <div style="display:flex;flex-direction:column;align-items:center;padding:60px 40px;text-align:center">
                        <div style="font-size:3em;margin-bottom:.5em">🔒</div>
                        <p style="margin:0 0 1em;color:var(--text-muted)">Encrypted note — enter password to view</p>
                        <div style="display:flex;gap:8px;align-items:center;width:100%;max-width:320px">
                            <input type="password" id="nb-enc-pw" placeholder="Password" autocomplete="current-password"
                                   style="flex:1;padding:6px 10px;border:1px solid var(--border);background:var(--bg2);color:var(--text);border-radius:4px;font-size:1em">
                            <button id="nb-enc-unlock-btn" class="nb-tool-btn">Unlock</button>
                        </div>
                        <div id="nb-enc-error" style="color:var(--red);margin-top:6px;min-height:1.2em;font-size:.9em"></div>
                    </div>`;
                const pw  = content.querySelector('#nb-enc-pw');
                const err = content.querySelector('#nb-enc-error');
                const doUnlock = async () => {
                    if (!pw.value) return;
                    const unlockBtn = content.querySelector('#nb-enc-unlock-btn');
                    unlockBtn.disabled = true; unlockBtn.textContent = '…';
                    try {
                        const r = await fetch('/api/note/decrypt', {
                            method: 'POST',
                            headers: {'Content-Type':'application/json'},
                            body: JSON.stringify({selector: note.selector, password: pw.value})
                        });
                        if (r.status === 401) { err.textContent = _t('msg_wrong_pw'); pw.select(); return; }
                        const d = await r.json();
                        _encPassword = pw.value;
                        _decryptAndRender(note, content, d.content);
                    } catch(e) {
                        err.textContent = _t('status_error') + ': ' + e.message;
                    } finally {
                        unlockBtn.disabled = false; unlockBtn.textContent = _t('btn_unlock');
                    }
                };
                pw.addEventListener('keydown', e => { if (e.key === 'Enter') doUnlock(); });
                content.querySelector('#nb-enc-unlock-btn').addEventListener('click', doUnlock);
            }
            return;
        } else if (note.__cachedRenderHtml) {
            // Render cache hit (cache: true frontmatter, settled on a prior visit --
            // see _maybeCaptureRenderCache): skip both the large-note server round trip
            // and the client-side markdown parse below entirely. For a type: book-sized
            // note, computing `html` is exactly the expensive work a revisit shouldn't
            // have to redo -- restore the settled snapshot and re-wire it without
            // touching the network (_finishRenderedFromCache, not _finishRendered).
            content.innerHTML = `<div class="nb-rendered">${note.__cachedRenderHtml}</div>`;
            _finishRenderedFromCache(content, note);
            return;
        } else {
            // Large or plain notes: render server-side to avoid freezing on marked.parse + innerHTML.
            // Triggered by frontmatter `large: true` or body > 100 KB.
            // Custom codeblocks and wikilinks are not processed in this path.
            if ((note.meta?.large || (note.body || '').length > 100000) && note.meta?.large !== false) {
                content.innerHTML = `<div class="nb-rendered" style="padding:40px;color:var(--text-muted)"><span class="nb-spin">⟳</span> Rendering…</div>`;
                fetch(`/api/render?selector=${encodeURIComponent(note.selector)}`)
                    .then(r => r.json())
                    .then(d => {
                        if (_activeNote !== note) return;
                        if (d.error) { content.innerHTML = `<div style="padding:40px;color:var(--red)">${_esc(d.error)}</div>`; return; }
                        content.innerHTML = `<div class="nb-rendered">${d.html}</div>`;
                        _finishRendered(content, note);
                        if (content.dataset.restoreScrollTop) {
                            const top = parseInt(content.dataset.restoreScrollTop, 10);
                            delete content.dataset.restoreScrollTop;
                            requestAnimationFrame(() => { content.scrollTop = top; });
                        }
                    })
                    .catch(e => { if (_activeNote !== note) return; content.innerHTML = `<div style="padding:40px;color:var(--red)">Render error: ${_esc(e.message)}</div>`; });
                return;
            }
            // Unknown types render as markdown. Only raw-display if there's genuinely no body to render.
                html = _renderFmFallback(note.meta) + _checkHtml + _renderMarkdown(note.body || '', note.selector);
        }

        content.innerHTML = `<div class="nb-rendered">${html}</div>`;
        _finishRendered(content, note);
    }

    // Enrich a rendered container: wikilinks, codeblocks, links, uuids, todos.
    // Does NOT append the annotation footnote — call _finishRendered for that.
    function _resolveInlineQueries(container, note) {
        container._inlinesSettled = false;
        const IQ_RE = /\{\{(\w+):\s*([^}]*?)\}\}/g;
        // Walk text nodes, skipping PRE/CODE so backtick examples aren't processed.
        const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT, {
            acceptNode(n) {
                let p = n.parentElement;
                while (p) {
                    if (['PRE','CODE','SCRIPT','STYLE'].includes(p.tagName))
                        return NodeFilter.FILTER_REJECT;
                    p = p.parentElement;
                }
                return n.textContent.includes('{{') ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
            }
        });
        const textNodes = [];
        let n;
        while ((n = walker.nextNode())) textNodes.push(n);

        const spans = [];
        for (const textNode of textNodes) {
            const text = textNode.textContent;
            const parts = [];
            let last = 0, m;
            IQ_RE.lastIndex = 0;
            while ((m = IQ_RE.exec(text)) !== null) {
                if (m.index > last) parts.push(document.createTextNode(text.slice(last, m.index)));
                const span = document.createElement('span');
                span.className = 'nb-inline-query';
                span.dataset.provider = m[1].toLowerCase();
                span.dataset.query    = m[2].trim();
                span.textContent = '⋯';
                parts.push(span);
                spans.push(span);
                last = m.index + m[0].length;
            }
            if (!parts.length) continue;
            if (last < text.length) parts.push(document.createTextNode(text.slice(last)));
            textNode.replaceWith(...parts);
        }

        const nb     = note?.notebook || NbNav.notebook;
        const signal = _renderAbort.signal;   // captured now; aborted if user navigates away
        const inlineSpans = [];
        let nonInlineCount = 0;
        for (const span of spans) {
            const { provider, query } = span.dataset;
            if (provider === 'inline') {
                inlineSpans.push(span);
                continue;
            }
            // Non-inline queries are cheap single-value lookups — fire in parallel
            nonInlineCount++;
            fetch(`/api/inline-query?provider=${encodeURIComponent(provider)}&query=${encodeURIComponent(query)}&notebook=${encodeURIComponent(nb)}&selector=${encodeURIComponent(note?.selector || '')}`, { signal })
                .then(r => r.json())
                .then(d => {
                    if (d.error) {
                        span.textContent = `{{${provider}: ${query}}}`;
                        span.classList.add('nb-iq-error');
                        span.title = d.error;
                    } else {
                        span.classList.add('nb-iq-done');
                        if (d.regen) {
                            span.textContent = '';
                            const val = document.createElement('span');
                            val.textContent = d.result;
                            const btn = document.createElement('button');
                            btn.className = 'nb-iq-refresh';
                            btn.textContent = '↻';
                            btn.title = 'Regenerate budget and refresh';
                            btn.onclick = async () => {
                                btn.disabled = true;
                                val.textContent = '⋯';
                                try {
                                    await fetch('/api/hledger/regen', {
                                        method: 'POST',
                                        headers: {'Content-Type': 'application/json'},
                                        body: JSON.stringify(d.regen)
                                    });
                                } catch (_) {}
                                try {
                                    const r2 = await fetch(`/api/inline-query?provider=${encodeURIComponent(provider)}&query=${encodeURIComponent(query)}&notebook=${encodeURIComponent(nb)}&selector=${encodeURIComponent(note?.selector || '')}`);
                                    const d2 = await r2.json();
                                    val.textContent = d2.error ? `{{${provider}: ${query}}}` : d2.result;
                                } catch (_) {
                                    val.textContent = `{{${provider}: ${query}}}`;
                                }
                                btn.disabled = false;
                            };
                            span.append(val, btn);
                        } else {
                            span.textContent = d.result;
                        }
                    }
                    _StatusPill.tick();
                })
                .catch(e => {
                    if (e.name === 'AbortError') return;
                    span.textContent = `{{${provider}: ${query}}}`;
                    span.classList.add('nb-iq-error');
                    _StatusPill.tick();
                });
        }
        if (nonInlineCount > 0) _StatusPill.add(nonInlineCount);

        // {{inline:}} alone on its own paragraph line was already converted to a
        // <div class="nb-inline-pending" data-query="..."> placeholder before marked ever
        // ran (see _renderMarkdown) -- pick those up here too, alongside any span-based
        // {{inline:}} found genuinely mid-sentence above, and merge in real document order
        // so "eager ones resolve sequentially top-to-bottom" still holds across both sources.
        for (const el of container.querySelectorAll('.nb-inline-pending[data-query]')) inlineSpans.push(el);
        inlineSpans.sort((a, b) =>
            (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) ? -1 : 1);

        // Inline includes: eager ones (near viewport) resolve sequentially top-to-bottom;
        // lazy ones (below fold) are deferred to an IntersectionObserver and resolve
        // independently as the user scrolls.  nb-inlines-settled fires after the eager
        // sequence so the TOC builds from above-fold content without waiting for the rest.
        if (inlineSpans.length) {
            _RenderBar.start(inlineSpans.length);
            _StatusPill.add(inlineSpans.length);
            const _pane = document.getElementById('nb-preview-content');
            let _remaining = inlineSpans.length;
            const _oneDone = () => {
                if (signal.aborted) return;
                if (--_remaining <= 0)
                    container.dispatchEvent(new CustomEvent('nb-inlines-complete', { bubbles: false }));
            };
            (async () => {
                for (const span of inlineSpans) {
                    if (signal.aborted) break;
                    if (_isNearViewport(span, _pane)) {
                        await _resolveInlineInclude(span, span.dataset.query, note, signal);
                        _oneDone();
                    } else {
                        _deferInlineInclude(span, note, _pane, container, signal, _oneDone);
                    }
                }
                if (!signal.aborted) {
                    container._inlinesSettled = true;
                    container.dispatchEvent(new CustomEvent('nb-inlines-settled', { bubbles: false }));
                    _RenderBar.done();
                }
            })();
        } else {
            container._inlinesSettled = true;
        }
    }

    // Resolves once the eager {{inline:}} includes have settled. Sticky: if every include
    // was deferred, nb-inlines-settled fires synchronously inside _resolveInlineQueries,
    // before a later caller could attach a listener.
    function _whenInlinesSettled(container) {
        if (container._inlinesSettled) return Promise.resolve();
        return new Promise(resolve =>
            container.addEventListener('nb-inlines-settled', resolve, { once: true }));
    }

    // Resolve a relative path or bare filename to an nb selector.
    // baseSelector: e.g. "accts:tutorial/07_first_commands.md"
    function _resolveRelPath(rawPath, baseSelector) {
        if (!rawPath) return '';
        if (/^\.?[\w-]+:/.test(rawPath)) return rawPath;  // already a full selector (inc. .lib:file)
        const ci     = (baseSelector || '').indexOf(':');
        const nb     = ci >= 0 ? baseSelector.slice(0, ci) : '';
        const rest   = ci >= 0 ? baseSelector.slice(ci + 1) : baseSelector;
        const folder = rest.includes('/') ? rest.slice(0, rest.lastIndexOf('/') + 1) : '';
        const parts  = (folder + rawPath).split('/').filter(Boolean);
        const resolved = [];
        for (const p of parts) {
            if (p === '..') resolved.pop();
            else if (p !== '.') resolved.push(p);
        }
        return nb ? `${nb}:${resolved.join('/')}` : resolved.join('/');
    }

    // {{inline: path}} — fetch target note body, render markdown inline.
    // {{inline: card path}} — same fetch, but try the target's own registered
    // plugin card renderer first (NbWeb.getPreviewRenderers, the exact dispatch
    // renderPreview itself uses for the main note view) -- falls back to plain
    // body markdown if the target has no registered renderer, so a typo or a
    // body-only note degrades to today's behavior rather than erroring.
    // Depth-guarded: included content is not processed for further {{inline:}} to
    // prevent recursion.
    async function _resolveInlineInclude(span, rawPath, note, signal) {
        // Two levels deep at most (a book chapter may include a section: features:
        // dashboard -> page -> docs:#Summary); a third is dropped, which also stops loops.
        let depth = 0;
        for (let el = span.closest('.nb-inline-content'); el; el = el.parentElement?.closest('.nb-inline-content')) depth++;
        if (depth >= 2) { span.remove(); return; }
        const rendered  = span.closest('.nb-rendered');
        const wantCard  = /^card\s+/i.test(rawPath.trim());
        // summary: a category dashboard as the README shows it, built by the server
        // (dashboard_summary.py, shared with the README exporter; 2026-10-08)
        const wantSummary = /^summary\s+/i.test(rawPath.trim());
        // contents [<section>]: a section's pages, nested, from its .index (dashboard_summary.py
        // contents(), shared with the README export); no target = this note (2026-10-13)
        const wantContents = /^contents(\s|$)/i.test(rawPath.trim());
        let targetRaw   = rawPath.trim().replace(/^(card|summary|contents)(\s+|$)/i, '');
        // note.md#Heading -- just that section (the help system's single-source docs)
        let section = null;
        const hashAt = targetRaw.indexOf('#');
        if (hashAt > 0) { section = targetRaw.slice(hashAt + 1).trim(); targetRaw = targetRaw.slice(0, hashAt).trim(); }
        const selector  = wantContents && !targetRaw ? (note?.selector || '') : _resolveRelPath(targetRaw, note?.selector || '');
        try {
            if (wantSummary || wantContents) {
                const api = wantContents ? 'contents' : 'summary';
                const r = await fetch(`/api/${api}?selector=${encodeURIComponent(selector)}`, { signal });
                if (!r.ok) throw new Error(`HTTP ${r.status}`);
                const d = await r.json();
                const wrap = document.createElement('div');
                wrap.className = `nb-inline-content nb-inline-${api}`;
                wrap.innerHTML = `<div class="nb-rendered">${_renderMarkdown(d.markdown || '', d.selector)}</div>`;
                _shiftChapterHeadings(wrap, _hostHeadingLevel(span));
                span.replaceWith(wrap);
                _enrichRendered(wrap, { selector: d.selector, notebook: d.notebook, meta: {} });
                return;
            }
            const r = await fetch(`/api/note?selector=${encodeURIComponent(selector)}&inline=1`, { signal });
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const d = await r.json();
            if (d.error) throw new Error(d.error);
            let html = null;
            if (wantCard) {
                await NbWeb.loadNotebookConfig(d.notebook);
                const rend = NbWeb.getPreviewRenderers(d.notebook, d)[0];
                if (rend) {
                    const raw = rend.render(d, { inline: true });
                    html = (raw instanceof Promise) ? await raw : raw;
                }
            }
            const gotCard = wantCard && html != null;
            if (html == null) {
                let body = d.body || '';
                if (section) {
                    body = _sliceSection(body, section);
                    if (body == null) throw new Error(`no section "${section}" in ${selector}`);
                }
                html = _renderMarkdown(body, d.selector || selector);
            }
            const wrap = document.createElement('div');
            wrap.className = gotCard ? 'nb-inline-content nb-inline-card' : 'nb-inline-content';
            wrap.innerHTML = `<div class="nb-rendered">${html}</div>`;
            // Card mode inlines the card only, never the note's own body prose (a card
            // renderer's own _cBody-style helper appends it as a sibling after the card,
            // e.g. `<div class="nb-card">...</div><div class="nb-card-body">...</div>`) --
            // djp: "should only inline: the card contents."
            if (gotCard) wrap.querySelector('.nb-card-body')?.remove();
            else _shiftChapterHeadings(wrap, _hostHeadingLevel(span));
            // An inlined card has no toolbar of its own to edit through (the Changes
            // panel belongs to whatever note is actually open) -- djp: "an inlined card
            // becomes one big clickable link to the source file." Whole-card click opens
            // the source note, except where the click actually landed on something the
            // card already made interactive (a tel:/mailto: link, a resolved wikilink).
            const cardEl = gotCard ? wrap.querySelector('.nb-card') : null;
            if (cardEl && d.selector) {
                cardEl.classList.add('nb-inline-card-link');
                cardEl.title = `Open ${d.title || d.filename || d.selector}`;
                cardEl.addEventListener('click', e => {
                    if (e.target.closest('a, .nb-wiki-link, button')) return;
                    openNote(d.selector);
                });
            }
            span.replaceWith(wrap);
            _enrichRendered(wrap, d);
            window.NbAuth?.applyVisibility();
        } catch (e) {
            if (e.name === 'AbortError') return;   // navigation cancelled this render
            const err = document.createElement('span');
            err.className = 'nb-iq-error';
            err.textContent = `[inline: ${rawPath}]`;
            err.title = String(e);
            span.replaceWith(err);
        } finally {
            _RenderBar.tick();
            _StatusPill.tick();
        }
    }

    // A chapter sits under the heading it's included under (2026-10-13): its headings keep their
    // levels relative to each other, shifted so its top heading is one level below the nearest
    // heading above it in the host. Headings inside other chapters don't count (the next chapter
    // after a chapter still hangs off the host's heading); a chapter containing this one does.
    // No heading above: unchanged. Never promoted; capped at h6. .tools/readme-export.py does
    // the same to the markdown (shift_headings). e2e: inline-headings.spec.js.
    function _hostHeadingLevel(span) {
        let root = span.closest('.nb-rendered');
        for (let up = root?.parentElement?.closest('.nb-rendered'); up; up = up.parentElement?.closest('.nb-rendered')) root = up;
        if (!root) return 0;
        let level = 0;
        for (const h of root.querySelectorAll('h1,h2,h3,h4,h5,h6')) {
            if (!(h.compareDocumentPosition(span) & Node.DOCUMENT_POSITION_FOLLOWING)) break;
            const chapter = h.closest('.nb-inline-content');
            if (chapter && !chapter.contains(span)) continue;
            level = +h.tagName[1];
        }
        return level;
    }

    function _shiftChapterHeadings(wrap, base) {
        const heads = [...wrap.querySelectorAll('h1,h2,h3,h4,h5,h6')];
        if (!base || !heads.length) return;
        const shift = base + 1 - Math.min(...heads.map(h => +h.tagName[1]));
        if (shift <= 0) return;
        for (const h of heads) {
            const n = document.createElement(`h${Math.min(6, +h.tagName[1] + shift)}`);
            for (const a of h.attributes) n.setAttribute(a.name, a.value);
            n.append(...h.childNodes);
            h.replaceWith(n);
        }
    }

    // The body of the section under a heading matching `heading` (case-insensitive), up to
    // the next heading of the same or higher level, without the heading line itself.
    // '#' lines inside fenced code don't count as headings. null if there's no such heading.
    function _sliceSection(body, heading) {
        const want = heading.trim().toLowerCase();
        const lines = body.split('\n');
        let fence = null, start = -1, level = 0;
        for (let i = 0; i < lines.length; i++) {
            const f = lines[i].match(/^\s*(`{3,}|~{3,})/);
            if (f) {
                if (!fence) fence = f[1][0];
                else if (f[1][0] === fence) fence = null;
                continue;
            }
            if (fence) continue;
            const h = lines[i].match(/^(#{1,6})\s+(.*?)\s*#*\s*$/);
            if (!h) continue;
            if (start < 0) {
                if (h[2].toLowerCase() === want) { start = i + 1; level = h[1].length; }
            } else if (h[1].length <= level) {
                return lines.slice(start, i).join('\n');
            }
        }
        return start < 0 ? null : lines.slice(start).join('\n');
    }

    // Returns true if el is within 500px below the visible bottom of scrollRoot
    // (or the window if scrollRoot is null).  Used to classify inline includes as
    // eager (fetch immediately) vs lazy (defer to IntersectionObserver).
    function _isNearViewport(el, scrollRoot) {
        const bottom = scrollRoot
            ? scrollRoot.getBoundingClientRect().bottom
            : window.innerHeight;
        return el.getBoundingClientRect().top < bottom + 500;
    }

    // Set up an IntersectionObserver on a lazy inline-include span.  Fires
    // _resolveInlineInclude exactly once when the span scrolls within 500px of the
    // scrollRoot's edge.  The span remains as a ⋯ placeholder until then.
    function _deferInlineInclude(span, note, scrollRoot, container, signal, onComplete) {
        let fired = false;
        let io;
        const load = () => {
            if (fired || signal?.aborted) return;
            fired = true;
            io?.disconnect();
            _resolveInlineInclude(span, span.dataset.query, note, signal).then(() => {
                if (!signal?.aborted && container) _scheduleTocRebuild(container, note);
                onComplete?.();
            });
        };
        io = new IntersectionObserver((entries, observer) => {
            if (!entries[0]?.isIntersecting) return;
            observer.disconnect();
            load();
        }, { root: scrollRoot ?? null, rootMargin: '500px' });
        io.observe(span);
        _StatusPill.registerForce(load);
    }

    // Synchronously prepend a rendering notice when a note has many inline includes
    // or a very large body — injected before any async fetch begins so the countdown
    // is accurate from the first include resolution.  Skipped for chapter containers.
    function _injectRenderingNotice(container, note) {
        const rendered = container.querySelector('.nb-rendered') ?? container;
        if (rendered.closest('.nb-inline-content')) return;
        if (rendered.querySelector('.nb-rendering-notice')) return;
        const n = rendered.querySelectorAll(
            _INLINE_PENDING).length;
        const bodyKb = Math.round((note?.body?.length || 0) / 1024);
        if (n < 5 && bodyKb < 50) return;
        const el = document.createElement('div');
        el.className = 'nb-rendering-notice';
        if (n >= 5) {
            el.innerHTML = `⏳ <span class="nb-rn-label">Rendering</span>` +
                `<span class="nb-rn-rest"> — ` +
                `<span class="nb-rn-count">${n}</span> includes to fetch</span>`;
        } else {
            el.innerHTML = `⏳ <span class="nb-rn-label">Rendering</span>` +
                `<span class="nb-rn-rest"> — ${bodyKb} KB file</span>`;
        }
        rendered.prepend(el);
    }

    // A relative href against a note selector ('home:recipes/x.md' + '../y.md' ->
    // 'home:y.md'). Drops any #fragment / ?query; null if it climbs out of the notebook.
    function _resolveRelativeHref(selector, href) {
        const colon = selector.indexOf(':');
        if (colon < 0) return null;
        const parts = selector.slice(colon + 1).split('/').slice(0, -1);
        let rel = href.replace(/[?#].*$/, '');
        try { rel = decodeURIComponent(rel); } catch (_) { /* keep as written */ }
        for (const seg of rel.split('/')) {
            if (seg === '' || seg === '.') continue;
            if (seg === '..') { if (!parts.length) return null; parts.pop(); }
            else parts.push(seg);
        }
        return parts.length ? `${selector.slice(0, colon)}:${parts.join('/')}` : null;
    }

    // ── Synchronous wiring ─────────────────────────────────────────────────────
    // Pure DOM work: event handlers, Prism, copy buttons, CSV → spreadsheet.
    // No network calls.  Safe to call multiple times (copy buttons are guarded
    // by nb-copy-added; Prism guards with .token check).
    function _wireContainer(container, note) {
        _renderCsvBlocks(container);

        if (typeof Prism !== 'undefined') {
            const toHighlight = [...container.querySelectorAll('pre > code[class*="language-"]')]
                .filter(el => !el.querySelector('.token'));
            if (toHighlight.length > 20 && typeof IntersectionObserver !== 'undefined') {
                // Many blocks: lazy-highlight only as they scroll into view
                const _obs = new IntersectionObserver((entries, observer) => {
                    entries.forEach(entry => {
                        if (!entry.isIntersecting) return;
                        observer.unobserve(entry.target);
                        Prism.highlightElement(entry.target);
                    });
                }, { rootMargin: '400px' });
                toHighlight.forEach(el => _obs.observe(el));
            } else {
                toHighlight.forEach(el => Prism.highlightElement(el));
            }
        }

        container.querySelectorAll('pre:not(.nb-copy-added)').forEach(pre => {
            const code = pre.querySelector('code');
            if (!code) return;
            pre.classList.add('nb-copy-added');
            const btn = document.createElement('button');
            btn.className = 'nb-copy-btn';
            btn.title = 'Copy to clipboard';
            btn.textContent = '⎘';
            btn.addEventListener('click', e => {
                e.stopPropagation();
                navigator.clipboard.writeText(code.innerText || code.textContent || '').then(() => {
                    btn.textContent = '✓';
                    setTimeout(() => { btn.textContent = '⎘'; }, 1500);
                }).catch(() => {});
            });
            pre.appendChild(btn);
        });

        const _hq = [NbNav.searchQuery?.trim(), NbNav.tagsQuery?.trim()]
            .filter(Boolean).join(' ');
        if (_hq) _highlightTerms(container.querySelector('.nb-rendered'), _hq);

        container.querySelectorAll('.nb-wiki-link').forEach(el => {
            el.addEventListener('click', async () => {
                const sel  = el.dataset.selector;
                const frag = el.dataset.fragment || '';
                // [[notebook:folder/]] -- open the folder in the list, and its own
                // folder/<folder>.md (its dashboard) if it has one, like a folder tab.
                const ft = (sel || '').trim();
                if (ft.endsWith('/')) {
                    const i  = ft.indexOf(':');
                    const nb = i > 0 ? ft.slice(0, i) : (note?.notebook || NbNav.notebook);
                    const folder = (i > 0 ? ft.slice(i + 1) : ft).replace(/\/+$/, '');
                    NbNav.showFolder?.(nb, folder);
                    const dash = `${nb}:${folder}/${folder.split('/').pop()}.md`;
                    try {
                        const r = await fetch(`/api/note?selector=${encodeURIComponent(dash)}`);
                        if (r.ok) await openNote(dash);
                    } catch (e) { /* folder only */ }
                    return;
                }
                if (sel) await openNote(await _resolveWikilinkSelector(sel));
                if (frag) {
                    const pane   = document.getElementById('nb-preview-content');
                    const fragLc = frag.toLowerCase().trim();
                    const slug   = fragLc.replace(/\s+/g, '-').replace(/[^\w-]/g, '');
                    const target = pane?.querySelector(`[id="${CSS.escape(slug)}"]`)
                        ?? [...(pane?.querySelectorAll('h1,h2,h3,h4,h5,h6') ?? [])]
                            .find(h => h.textContent.trim().toLowerCase() === fragLc);
                    target?.scrollIntoView({ behavior: 'smooth', block: 'start' });
                }
            });
        });

        container.querySelectorAll('.nb-tag-link').forEach(el => {
            el.addEventListener('click', () => {
                const tag      = el.textContent.trim();
                const norm     = tag.startsWith('#') ? tag : '#' + tag;
                const tagsEl   = document.getElementById('nb-tags');
                const tagsCl   = document.getElementById('nb-tags-clear');
                const current  = NbNav.tagsQuery?.trim() || '';
                const newQuery = current.includes(norm) ? current
                               : current ? current + ' ' + norm : norm;
                tagsEl.value   = newQuery;
                if (tagsCl) tagsCl.hidden = false;
                NbNav.setTagsQuery(newQuery);
                NbNav.reexecute();
            });
        });

        // When container itself is .nb-rendered (e.g. test block output), query a[href] directly.
        const _linkEls = container.classList.contains('nb-rendered')
            ? container.querySelectorAll('a[href]')
            : container.querySelectorAll('.nb-rendered a[href]');
        _linkEls.forEach(el => {
            const href = el.getAttribute('href');
            if (!href) return;
            if (/^(https?|mailto|ftp):/.test(href)) {
                el.setAttribute('target', '_blank');
                el.setAttribute('rel', 'noopener noreferrer');
            } else if (href.startsWith('note:')) {
                const path = decodeURIComponent(href.slice(5));
                el.addEventListener('click', e => { e.preventDefault(); openNote(path); });
                el.classList.add('nb-nb-link');
            } else if (href.startsWith('term:')) {
                const raw = decodeURIComponent(href.slice(5));
                const cmd = raw.replace(/\{(file|dir|name|selector|notebook|title)\}/g, (_, v) => ({
                    file:     note?.path     || '',
                    dir:      note?.path     ? note.path.replace(/\/[^/]+$/, '') : '',
                    name:     note?.filename ? note.filename.replace(/\.[^.]+$/, '') : '',
                    selector: note?.selector || '',
                    notebook: note?.notebook || '',
                    title:    note?.title    || '',
                })[v] ?? '');
                el.addEventListener('click', e => { e.preventDefault(); NbWeb.runInTerminal(cmd); });
                el.classList.add('nb-term-link');
            } else if (/^[a-z][a-z0-9_-]*:[^/]/.test(href)) {
                el.addEventListener('click', e => { e.preventDefault(); openNote(href); });
                el.classList.add('nb-nb-link');
            } else if (note?.selector && !/^([a-z][a-z0-9+.-]*:|[#/?])/i.test(href)) {
                // Plain relative link ([x](s5.journal), ./x, ../x), as the phone's Documents
                // app writes them: open it in-app, resolved against this note's folder.
                // Left alone, the browser loads /<file> and the 404 fallback reboots the app.
                const target = _resolveRelativeHref(note.selector, href);
                if (target) {
                    el.addEventListener('click', e => { e.preventDefault(); openNote(target); });
                    el.classList.add('nb-nb-link');
                }
            }
        });

        _wrapUuids(container);
        container.querySelectorAll('.nb-uuid-ref').forEach(el =>
            el.addEventListener('click', e => _showInfoPopover(e, el.dataset.uuid)));

        container.querySelectorAll('.nb-todo-check').forEach(cb => {
            cb.addEventListener('change', () => _toggleTask(note?.selector, cb.dataset.task, cb.checked));
        });
    }

    // ── Async fetching ─────────────────────────────────────────────────────────
    // Fires all network-bound render work: inline includes, codeblock renderers,
    // wikilink label resolution.  Does not repeat sync wiring.
    function _fetchContainer(container, note) {
        _resolveInlineQueries(container, note);

        // Phase gate: wait for eager inline includes before firing codeblocks and
        // wikilinks.  Inline includes load sequentially and dispatch nb-inlines-settled
        // when the eager sequence is done; if there are no inlines (or all are lazy)
        // the event fires immediately, so non-book notes see no delay.
        (async () => {
            const signal  = _renderAbort.signal;
            const inlines = container.querySelectorAll(_INLINE_PENDING);
            if (inlines.length) {
                await _whenInlinesSettled(container);
            }
            if (signal.aborted) return;
            await NbWeb.renderCodeblocks(container);
            if (signal.aborted) return;
            // Dispatched here unconditionally now, not from inside check's own render --
            // check execution is deferred (see _deferCheckBlocks below) and this event is
            // also the TOC-rebuild fallback trigger for toc:true notes with no inline
            // includes (_watchInlineTocRebuild); it must not wait on however long checks take,
            // and today it silently never fired at all for notes with zero check blocks.
            container.dispatchEvent(new CustomEvent('nb-tests-settled', { bubbles: false }));
            _resolveWikilinks(container);
            _deferCheckBlocks(container, note, signal);
        })();
    }

    // Check execution (Form-2/ambient, glob-driven) runs strictly after everything else
    // has settled -- it's the slowest, lowest-priority part of a render, and used to
    // share NbWeb.renderCodeblocks' serial loop with every other plugin's codeblocks,
    // blocking all of them behind it. Fire-and-forget from _fetchContainer, not awaited.
    function _deferCheckBlocks(container, note, signal) {
        (async () => {
            for (let tries = 0; tries < 5; tries++) {
                await _StatusPill.whenIdle();
                if (signal.aborted) return;
                // whenIdle() is a trigger, not a completion guarantee (see
                // _maybeCaptureRenderCache's own comment) -- re-verify structurally with a
                // bounded retry rather than trusting the first zero or looping forever.
                if (!container.querySelector('.nb-inline-query, .nb-spin')) break;
                await new Promise(resolve => setTimeout(resolve, 150));
            }
            if (signal.aborted) return;
            await NbWeb.renderCheckBlocks?.(container, { signal });
            if (signal.aborted || !note?.meta?.cache || note.__cachedRenderHtml) return;
            // Check's own rendered output can itself contain further async work (e.g. a
            // nested interactive widget embedded in a failing check's result card) that
            // hasn't settled the instant renderCheckBlocks resolves -- retry the capture
            // attempt itself, same bounded-retry shape as the pre-check wait above, rather
            // than giving up permanently on a single miss (found live 2026-08-02: a stray
            // .nb-spin from an embedded widget inside an hl-entry-day/hl-entry-week check
            // result silently and permanently disabled render-cache for the note).
            for (let tries = 0; tries < 5; tries++) {
                _maybeCaptureRenderCache(container, note);
                if (note.__cachedRenderHtml) return;
                if (signal.aborted) return;
                await new Promise(resolve => setTimeout(resolve, 150));
            }
        })();
    }

    // Combined entry point — wire then fetch.  Used for the main note body,
    // chapter inclusions, and the annotation foot.
    function _enrichRendered(container, note) {
        _wireContainer(container, note);
        _fetchContainer(container, note);
        _applyFoldableHeadings(container, note);
        if (note?.meta?.cache && !note.__cachedRenderHtml) {
            _StatusPill.whenIdle().then(() => _maybeCaptureRenderCache(container, note));
        }
    }

    // Snapshot the settled .nb-rendered HTML for cache:true notes, so a revisit can skip
    // the whole pipeline (see _finishRenderedFromCache). Only writes the cache if
    // nothing is still mid-flight anywhere in the subtree, including chapters --
    // .nb-inline-query marks any unresolved inline/lazy span, .nb-spin is the spinner
    // class every codeblock renderer clears on completion. _StatusPill.whenIdle() is
    // only the trigger to check, not proof of completion -- it can pass through a
    // transient zero between async phases (inlines just settled, codeblocks not yet
    // registered) or before a lazy chapter's IntersectionObserver has even fired. If
    // anything's still pending, skip silently -- caching an incomplete render would
    // freeze "⋯"/spinner placeholders forever, since restore never re-fetches. Missing
    // an optimization once is safe; caching wrong isn't (see the 2026-06-13 revert this
    // is specifically designed to avoid repeating -- claude:nb-web render pipeline docs).
    function _maybeCaptureRenderCache(container, note) {
        if (note.__cachedRenderHtml) return;   // already captured (e.g. two idle events raced)
        const rendered = container.querySelector('.nb-rendered');
        if (!rendered) return;
        if (rendered.querySelector('.nb-inline-query, .nb-spin')) return;   // still mid-flight somewhere

        const clone = rendered.cloneNode(true);
        // Strip wiring-injected artifacts: their guard classes would make a fresh
        // _wireContainer/_applyFoldableHeadings pass on restore skip re-attaching the
        // listeners these elements need (innerHTML never serializes JS listeners).
        clone.querySelectorAll('.nb-copy-btn').forEach(el => el.remove());
        clone.querySelectorAll('.nb-copy-added').forEach(el => el.classList.remove('nb-copy-added'));
        clone.querySelectorAll('.nb-fold-toggle').forEach(el => el.remove());
        note.__cachedRenderHtml = clone.innerHTML;
    }

    // foldable: patterns -> RegExps, case-insensitive unless the pattern starts with (?-i)
    // (JavaScript has no inline flags, so '(?-i)Ideas' used to be a syntax error and the pattern
    // was dropped; 2026-10-07, foldable.spec.js). Bad patterns are skipped.
    function _foldPatterns(raw) {
        if (!raw) return [];
        return (Array.isArray(raw) ? raw : [raw]).map(p => {
            let src = String(p), flags = 'i';
            if (src.startsWith('(?-i)')) { src = src.slice(5); flags = ''; }
            try { return new RegExp(src, flags); } catch(_) { return null; }
        }).filter(Boolean);
    }

    function _applyFoldableHeadings(container, note) {
        // note's own foldable:, else a folder/notebook config's (effective_fm; 'foldable' is in
        // _FM_BLOCK_KEYS since 2026-10-07)
        const patterns = _foldPatterns(note?.meta?.foldable ?? note?.effective_fm?.foldable);
        if (!patterns.length) return;

        const rendered = container.querySelector('.nb-rendered');
        if (!rendered) return;
        const headings = [...rendered.querySelectorAll('h1,h2,h3,h4,h5,h6')];

        for (const h of headings) {
            const level  = parseInt(h.tagName[1]);
            const raw    = '#'.repeat(level) + ' ' + h.textContent.trim();
            if (!patterns.some(re => re.test(raw))) continue;

            // Collect fold content — siblings until next heading of equal or higher level
            const getFoldEls = () => {
                const els = [];
                let el = h.nextElementSibling;
                while (el) {
                    if (el.matches('h1,h2,h3,h4,h5,h6') && parseInt(el.tagName[1]) <= level) break;
                    els.push(el);
                    el = el.nextElementSibling;
                }
                return els;
            };

            const key     = `nb-fold:${note?.selector || ''}:${raw}`;
            const toggle  = document.createElement('span');
            toggle.className  = 'nb-fold-toggle';
            toggle.setAttribute('aria-label', 'toggle section');
            h.prepend(toggle);

            const applyState = folded => {
                toggle.textContent = folded ? '▸' : '▾';
                toggle.classList.toggle('nb-fold-closed', folded);
                getFoldEls().forEach(el => { el.hidden = folded; });
                localStorage.setItem(key, folded ? '1' : '0');
            };

            const stored = localStorage.getItem(key);
            applyState(stored === '1');

            toggle.addEventListener('click', e => {
                e.stopPropagation();
                applyState(!toggle.classList.contains('nb-fold-closed'));
            });
            h.style.cursor = 'pointer';
            h.addEventListener('click', e => {
                if (e.target === toggle) return;
                applyState(!toggle.classList.contains('nb-fold-closed'));
            });
        }
    }

    function _buildToc(container, note) {
        const rendered = container.querySelector('.nb-rendered');
        if (!rendered) return;
        const headings = [...rendered.querySelectorAll('h1, h2, h3, h4')];
        if (headings.length < 2) return;
        const slugCount = {};
        for (const h of headings) {
            if (!h.id) {
                let slug = h.textContent.trim().toLowerCase()
                    .replace(/[^\w\s-]/g, '').replace(/[\s_]+/g, '-')
                    .replace(/-+/g, '-').replace(/^-|-$/g, '') || 'section';
                const n = slugCount[slug] ?? 0;
                slugCount[slug] = n + 1;
                h.id = n === 0 ? slug : `${slug}-${n}`;
            }
        }

        const tocBar = document.getElementById('nb-toc-bar');
        if (!tocBar) return;

        const summary = document.createElement('summary');
        summary.className = 'nb-toc-header';
        const sel = note.selector || '';
        const raw = sel.includes(':') ? sel.slice(sel.indexOf(':') + 1) : sel;
        const parts = raw ? raw.split('/') : [];
        const file   = parts[parts.length - 1] || '';
        const parent = parts.length > 1 ? parts[parts.length - 2] : '';
        const notePath = parent ? `~/..${parent}/${file}` : (file ? `~/${file}` : '');
        summary.innerHTML = `<span class="nb-toc-label">TOC</span>`
            + (notePath ? `<span class="nb-toc-path">${notePath}</span>` : '')
            + `<span class="nb-toc-meta">${headings.length} ↑</span>`;
        tocBar.innerHTML = '';
        tocBar.appendChild(summary);

        const ul = document.createElement('ul');
        const pane = document.getElementById('nb-preview-content');
        for (const h of headings) {
            const li = document.createElement('li');
            li.className = `nb-toc-${h.tagName.toLowerCase()}`;
            const a = document.createElement('a');
            a.href = '#' + h.id;
            a.textContent = h.textContent;
            a.addEventListener('click', e => {
                e.preventDefault();
                pane?.querySelector(`#${CSS.escape(h.id)}`)
                    ?.scrollIntoView({ behavior: 'smooth', block: 'start' });
                tocBar.open = false;
            });
            li.appendChild(a);
            ul.appendChild(li);
        }
        tocBar.appendChild(ul);
        tocBar.hidden = false;
    }

    function _finishRendered(container, note) {
        _enrichRendered(container, note);
        _finishRenderedTail(container, note);
    }

    // Render-cache restore path: wires an already-settled snapshot (see
    // _maybeCaptureRenderCache) without re-fetching anything. Runs only the
    // synchronous half (_wireContainer + _applyFoldableHeadings) -- never
    // _fetchContainer, so no inline includes, codeblocks, or wikilink lookups fire.
    // Still runs the same tail as a normal render (TOC, tabs, FM blocks, annotation,
    // xref, badges) since those reflect current state, not the cached note body.
    function _finishRenderedFromCache(container, note) {
        _wireContainer(container, note);
        _applyFoldableHeadings(container, note);
        _finishRenderedTail(container, note);
    }

    // Everything _finishRendered does after enrichment -- shared with the render-cache
    // restore path (_finishRenderedFromCache), which wires a container without calling
    // _fetchContainer (no network calls) but still needs this same tail: TOC, tabs, FM
    // blocks, annotation, xref, badges. Kept as one function so the two paths can't drift.
    function _finishRenderedTail(container, note) {
        const tocBar = document.getElementById('nb-toc-bar');
        if (tocBar) tocBar.hidden = true;
        if (note?.meta?.toc) {
            _buildToc(container, note);
            if (NbWeb.getCodeblockRenderer?.('toc')) {
                if (tocBar) tocBar.hidden = true;
            } else {
                _markTocPartial(container);
            }
        }
        if (note?.meta?.toc || note?.effective_fm?.toc || container.querySelector('.nb-toc-block'))
            _watchInlineTocRebuild(container, note);
        _buildTabs(note);
        _buildFmBlocks(note);
        _appendAnnotation(container, note);
        if (note?.effective_xref ?? note?.meta?.xref) _enrichXref(container, note);
        _injectAccessBadge(note);
        _injectClaudeBadge(note);
        _injectTestBadge(note);
        NbUiChrome.refreshExtrasState(note);
    }

    // Tab labels (alias -> title -> filename), cached per target for the session. They used to
    // be fetched fresh on every navigation, all at once; quick tab hopping then filled the
    // browser's six connections and stalled page loads. Fetched one at a time now, and a
    // rebuilt strip stops the old one's fetches (_tabsGen).
    const _tabLabelCache = new Map();
    let _tabsGen = 0;

    async function _buildTabs(note) {
        const bar = document.getElementById('nb-tabs-bar');
        if (!bar) return;
        const gen = ++_tabsGen;
        if (note?.selector) _tabLabelCache.set(note.selector, note.meta?.alias || note.title || note.filename || note.selector);
        const pendingLabels = [];
        bar.innerHTML = '';
        bar.hidden = true;

        const rawTabs = note?.meta?.tabs ?? note?.effective_fm?.tabs;
        if (!rawTabs) return;
        const entries = Array.isArray(rawTabs) ? rawTabs : String(rawTabs).split(',').map(s => s.trim()).filter(Boolean);
        if (!entries.length) return;

        // Resolve a relative tab entry to a full selector.
        // Entries can be: bare filename, relative path (../folder/file.md), or full selector (nb:file.md)
        function _resolveTabEntry(entry) {
            if (entry.includes(':')) return entry;  // already a full selector
            const nb  = note.notebook || NbNav.notebook;
            // A note's own tabs: are relative to its folder (from its selector path;
            // note.filename is the bare name). Inherited ones are relative to the folder whose
            // config set them (tabs_base from /api/note; '' = the notebook root).
            const path = (note.selector || '').includes(':') ? note.selector.slice(note.selector.indexOf(':') + 1) : '';
            const rel = note?.meta?.tabs != null ? path.split('/').slice(0, -1).join('/') : (note.tabs_base || '');
            // Normalise ../  paths relative to note's folder
            const parts = (rel ? rel + '/' : '') + entry;
            const resolved = parts.split('/').reduce((acc, seg) => {
                if (seg === '..') { acc.pop(); } else if (seg && seg !== '.') { acc.push(seg); }
                return acc;
            }, []);
            // A bare name with no extension means a note: `note-list` -> note-list.md
            const last = resolved[resolved.length - 1] || '';
            if (!entry.endsWith('/') && last && !last.includes('.')) resolved[resolved.length - 1] = last + '.md';
            return nb + ':' + resolved.join('/') + (entry.endsWith('/') ? '/' : '');
        }

        bar.hidden = false;

        for (const entry of entries) {
            const raw = entry.trim();
            const isFolder = raw.endsWith('/');
            const sel = _resolveTabEntry(raw);
            const active = sel === note.selector;
            const btn = document.createElement('button');
            btn.className = 'nb-tab' + (active ? ' nb-tab--active' : '');
            btn.dataset.selector = sel;   // the resolved target, for debugging and tests
            if (active && note.tag_color) {
                const tc = _matchTagColor(note.tag_color, note.tags);
                if (tc) btn.style.setProperty('--tab-active-color', tc);
            }

            if (isFolder) {
                // Label: last non-empty path segment of the folder path
                const segments = raw.replace(/\/$/, '').split(/[:/]/);
                btn.textContent = segments.filter(Boolean).pop() || raw;
                if (!active) btn.addEventListener('click', () => {
                    const [nb, ...rest] = sel.split(':');
                    NbNav.showFolder(nb, rest.join(':').replace(/\/+$/, ''));   // '' = notebook root
                });
            } else {
                const cached = _tabLabelCache.get(sel);
                btn.textContent = cached || sel.split(':').pop().replace(/\.md$/, '');  // interim label
                if (!active) btn.addEventListener('click', () => openNote(sel));
                if (!cached) pendingLabels.push([sel, btn]);
            }
            bar.appendChild(btn);
        }
        for (const [sel, btn] of pendingLabels) {
            if (gen !== _tabsGen) return;   // the strip was rebuilt; its own pass takes over
            try {
                const r = await fetch('/api/note?selector=' + encodeURIComponent(sel));
                const d = r.ok ? await r.json() : null;
                if (d) {
                    _tabLabelCache.set(sel, d.meta?.alias || d.title || d.filename || sel);
                    btn.textContent = _tabLabelCache.get(sel);
                }
            } catch (e) { /* keep the interim label */ }
        }
    }

    async function _buildFmBlocks(note) {
        const wrap = document.getElementById('nb-fm-blocks');
        if (!wrap) return;
        wrap.innerHTML = '';
        wrap.hidden = true;
        if (!note?.meta) return;

        const fu = NbWeb.fmUtils;
        const blockData = []; // { block, renderer, fmKey }

        const fmSource = { ...(note.effective_fm || {}), ...note.meta };

        // Apply theme from config chain; fall back to 'default' when unset
        const noteTheme = fmSource.theme || 'default';
        if (noteTheme !== NbTheme.getSlug())
            NbTheme.apply(noteTheme, NbTheme.getMode());

        const _tocMin = fmSource.toc_min != null ? Number(fmSource.toc_min) : null;
        for (const [key, val] of Object.entries(fmSource)) {
            if (key === 'check') continue;
            if (key === 'toc' && _tocMin != null) {
                const pane = document.getElementById('nb-preview-content');
                const hCount = pane ? pane.querySelectorAll('h1,h2,h3,h4,h5,h6').length : 0;
                if (hCount < _tocMin) continue;
            }
            const r = NbWeb.getCodeblockRenderer(key);
            if (!r) continue;
            let query = val === true ? '' : String(val ?? '').trim();
            if (key === 'cfg') query = _mergeCfgTokens(query, note);
            const tmp = document.createElement('div');
            tmp.innerHTML = r.html(query);
            const block = tmp.firstElementChild;
            if (!block) continue;
            if (r.renderOne && fu?.buildFmSkeleton) fu.buildFmSkeleton(block, key);
            wrap.appendChild(block);
            const bCls = [...block.classList].find(c => c.endsWith('-block')) || 'block';
            const bId  = block.dataset.cmd || block.dataset.query || block.dataset.period || '';
            blockData.push({ block, renderer: r, fmKey: `nb-fm:${bCls}:${bId}` });
        }
        if (!blockData.length) return;
        wrap.hidden = false;

        const wireFm = (block, fmKey) => {
            const hdr = block.querySelector('[class*="-header"]');
            if (hdr && !hdr.dataset.fmWired) {
                hdr.dataset.fmWired = '1';
                hdr.addEventListener('click', () => setTimeout(() => {
                    block.classList.contains('nb-collapsed')
                        ? localStorage.removeItem(fmKey)
                        : localStorage.setItem(fmKey, '1');
                }, 0));
            }
        };

        const eagerRenderers = new Set();
        const lazyRenders = [];
        for (const { block, renderer, fmKey } of blockData) {
            const wasOpen = localStorage.getItem(fmKey) === '1';
            if (renderer.renderOne && fu?.buildFmSkeleton) {
                // Lazy: always start collapsed; render body only on first expand
                block.classList.add('nb-collapsed');
                let rendered = false;
                const doRender = async () => {
                    if (rendered) return;
                    rendered = true;
                    NbWeb.statusPill?.add(1);
                    try { await renderer.renderOne(block); }
                    finally { NbWeb.statusPill?.tick(); }
                    wireFm(block, fmKey);
                };
                const skelHdr = block.querySelector('[class*="-header"]');
                if (skelHdr && !skelHdr.dataset.fmWired) {
                    skelHdr.dataset.fmWired = '1';
                    skelHdr.addEventListener('click', () => {
                        const nowCollapsed = block.classList.toggle('nb-collapsed');
                        nowCollapsed ? localStorage.removeItem(fmKey) : localStorage.setItem(fmKey, '1');
                        if (!nowCollapsed) doRender();
                    });
                }
                lazyRenders.push(doRender);
            } else {
                // Eager: render immediately (tui, check, no-renderOne renderers)
                if (!wasOpen) block.classList.add('nb-collapsed');
                eagerRenderers.add(renderer);
            }
        }

        if (eagerRenderers.size) {
            for (const r of eagerRenderers) await r.render(wrap);
            for (const { block, renderer, fmKey } of blockData) {
                if (!renderer.renderOne) wireFm(block, fmKey);
            }
        }

        // Background render: populate bar metadata while idle so headers show real
        // data (counts, balances, etc.) even if the user never opens a block.
        // doRender() is idempotent — user clicks before idle fires win the race.
        if (lazyRenders.length) {
            const bgRender = async () => { for (const fn of lazyRenders) await fn(); };
            if (typeof requestIdleCallback !== 'undefined') {
                requestIdleCallback(() => bgRender(), { timeout: 8000 });
            } else {
                setTimeout(bgRender, 200);
            }
        }
    }

    // Build synthetic Type-1 test fences from `tests:` FM or config chain.
    // check: hl-          → one block running all hl-* scripts
    // check: [nb-, hl-]   → two blocks, one per prefix
    // check: ""           → empty string suppresses inherited (returns '')
    // check_add: unions in additions from every config level (never overrides)
    // check_skip: subtracts from the resolved (check ∪ check_add) set — a
    //             skip entry ending in '-' excludes any token sharing that
    //             family prefix (whole family-glob token or individual
    //             script name alike); an exact entry excludes only itself.
    //             Applies unconditionally from every level, same as
    //             check_add — a note's own check: does not grant immunity.
    // Dotfiles used to be hardcoded-excluded here ("dotfiles are the SOURCE
    // of config, never self-inject"). Removed 2026-07-07: dotfiles cascade
    // like every other note type now (djp's own real .djp.md sets check_add:
    // and expects it to render) -- see claude:mainjs-check-cascade-fix.md for
    // the full reasoning. Note dotfiles were ALSO independently broken by the
    // renderPreview() branch-dispatch bug this same fix addresses (they go
    // through the _pluginHtml !== null branch via nbweb-specialty.js's
    // registered renderer, not the generic fallback) -- both bugs applied to
    // dotfiles simultaneously; both are fixed here.
    // cfg_attr_add:/cfg_attr_skip: — second use of the check_add:/check_skip:
    // accumulate pattern (see .rules/checks.md). cfg:'s org/tree attribute-
    // token list (`org access, access:guest, ...`) is override-replace by
    // default, same as check: was before check_add:/check_skip: existed;
    // this lets a deeper config extend/trim that list without restating it
    // whole. Only touches org/tree-mode values (the only cfg: shape with a
    // token list to accumulate into) — bare/key-target cfg: forms pass
    // through unchanged. Named cfg_attr_* rather than cfg_add:/cfg_skip: —
    // plain cfg_skip: already means something else (a per-node bool that
    // collapses that node's children in the org/tree chart display); reusing
    // it here would collide.
    function _mergeCfgTokens(raw, note) {
        const m = /^(org|tree)\b(.*)$/i.exec(raw || '');
        if (!m) return raw;
        const [, mode, rest] = m;

        const addRaw  = [note?.meta?.cfg_attr_add, note?.effective_cfg_attr_add].filter(Boolean).join(' ');
        const skipRaw = [note?.meta?.cfg_attr_skip, note?.effective_cfg_attr_skip].filter(Boolean).join(' ');
        if (!addRaw && !skipRaw) return raw;

        let tokens = rest.trim().split(/[\s,]+/).filter(Boolean);
        const adds = addRaw.trim().split(/[\s,]+/).filter(Boolean);
        tokens = [...new Set([...tokens, ...adds])];

        const skips = skipRaw.trim().split(/[\s,]+/).filter(Boolean);
        if (skips.length) tokens = tokens.filter(t => !skips.includes(t));

        return `${mode} ${tokens.join(' ')}`;
    }

    function _virtualTestPrefix(note) {
        // Per-note FM check: wins; fall back to effective value from config chain
        const raw = (note?.meta?.check !== undefined)
            ? note.meta.check
            : note?.effective_checks;
        // null, undefined, or empty string all suppress the base set
        const base = (raw == null || raw === '' || raw === false) ? [] :
            Array.isArray(raw)
                ? raw.map(s => String(s).trim()).filter(Boolean)
                : String(raw).trim().split(/[\s,]+/).filter(Boolean);

        // check_add: unions from note FM + every config level (never overrides)
        const addRaw = [note?.meta?.check_add, note?.effective_check_add]
            .filter(Boolean).join(' ');
        const adds = addRaw.trim().split(/[\s,]+/).filter(Boolean);

        const all = [...new Set([...base, ...adds])];
        if (!all.length) return '';

        // check_skip: unions from note FM + every config level (never overrides)
        const skipRaw = [note?.meta?.check_skip, note?.effective_check_skip]
            .filter(Boolean).join(' ');
        const skips = skipRaw.trim().split(/[\s,]+/).filter(Boolean);

        const filtered = skips.length
            ? all.filter(tok => !skips.some(skip =>
                skip.endsWith('-') ? (tok === skip || tok.startsWith(skip)) : tok === skip))
            : all;
        if (!filtered.length) return '';
        return filtered.map(p => `\`\`\`check\n${p}\n\`\`\``).join('\n') + '\n\n';
    }

    const _ACCESS_LEVELS = ['guest', 'user', 'office', 'admin', 'tech'];

    function _injectAccessBadge(note) {
        // Remove any existing badge; restore bar visibility if it was badge-only
        const oldBadge = document.getElementById('nb-access-badge');
        if (oldBadge) {
            oldBadge.remove();
            const bar    = document.getElementById('nb-cmd-output-bar');
            const tokDiv = document.getElementById('nb-cmd-output-tokens');
            if (bar && tokDiv && !tokDiv.hasChildNodes()) bar.hidden = true;
        }

        const nbCfg = NbWeb.getCachedNotebookConfig(note?.notebook);
        // access_badge is a notebook/folder config setting — never read from note.meta,
        // since dotfile frontmatter (e.g. .accts.md) would trigger it when viewed as a note.
        const enabled = /^(true|yes|1|on)$/i.test(String(nbCfg?.access_badge ?? ''));
        if (!enabled) return;

        // effective_access from backend is the full resolved chain
        // (note FM → folder config walk-up → notebook → global).
        // Fall back to nbCfg.access only if the note predates the field.
        const access    = note?.effective_access
                          ? String(note.effective_access)
                          : (note?.meta?.access ? String(note.meta.access)
                             : (nbCfg?.access   ? String(nbCfg.access) : 'user'));
        const inherited = !note?.meta?.access;
        const isUser    = !_ACCESS_LEVELS.includes(access);

        const clearBtn = document.getElementById('nb-cmd-output-clear');
        const bar      = document.getElementById('nb-cmd-output-bar');
        if (!clearBtn || !bar) return;

        const badge = document.createElement('span');
        badge.id        = 'nb-access-badge';
        badge.className = 'nb-access-badge' + (inherited ? ' nb-access-badge--inherited' : '');
        badge.dataset.level = isUser ? 'username' : access;
        badge.textContent   = isUser ? `@${access}` : access;
        badge.title = `access: ${access}${inherited ? ' (inherited)' : ' (inherited from notebook)'}`;
        bar.insertBefore(badge, clearBtn);
        bar.hidden = false;
    }

    // nbweb-claude's badge — a one-off kernel function mirroring
    // _injectAccessBadge exactly (option 1, confirmed 2026-07-09; option 2,
    // a generic registerEnrichHook plugins could hook into instead of the
    // kernel calling a plugin-specific function by name, flagged as a
    // followup — see claude:nbweb-claude v2 design doc § Repo & installation
    // mechanics). Badge logic lives here rather than in the plugin repo
    // because no such hook exists yet; revisit if/when it does.
    function _injectClaudeBadge(note) {
        const oldBadge = document.getElementById('nb-claude-badge');
        if (oldBadge) oldBadge.remove();

        // effective_claude from backend is the resolved cascade (note claude:
        // → notebook config claude: → '' if unset anywhere). Empty means no
        // badge — unlike access, there's no fallback default; unconfigured
        // is a real, common, silent "off" state, not an edge case.
        const model = note?.effective_claude ? String(note.effective_claude) : '';
        if (!model) return;

        const clearBtn = document.getElementById('nb-cmd-output-clear');
        const bar      = document.getElementById('nb-cmd-output-bar');
        if (!clearBtn || !bar) return;

        const inherited = !note?.meta?.claude;

        const badge = document.createElement('span');
        badge.id        = 'nb-claude-badge';
        badge.className = 'nb-claude-badge' + (inherited ? ' nb-claude-badge--inherited' : '');
        badge.dataset.model = model;
        badge.textContent   = `claude: ${model}`;
        badge.title = `claude: ${model}${inherited ? ' (inherited from notebook)' : ''}`;
        bar.insertBefore(badge, clearBtn);
        bar.hidden = false;
    }

    // test_badge: a tech-only pill in the 3rd bar showing the test battery's last recorded run
    // (GET /api/test-status -> .last-run.json). Unlike access_badge it may come from the note's
    // own frontmatter OR the notebook config -- it's a harmless informational flag, no dotfile
    // gotcha to guard. A string value is a note selector the pill links to (the `sysadmin tests`
    // page); a bare `true` shows the pill with its tooltip and no link. Absent when there's no
    // snapshot or the viewer isn't tech (the endpoint 403s/[]'s) -- so it stays off in the
    // container and for everyone below tech, with no special-casing here.
    async function _injectTestBadge(note) {
        document.getElementById('nb-test-badge')?.remove();
        const nbCfg = NbWeb.getCachedNotebookConfig(note?.notebook);
        const raw   = note?.meta?.test_badge ?? nbCfg?.test_badge;
        if (raw === undefined || raw === null || raw === false || /^(false|no|0|off)$/i.test(String(raw))) return;
        const target = /[:/]/.test(String(raw)) ? String(raw).trim() : '';   // a selector, else no link

        let d;
        try {
            const r = await fetch('/api/test-status');
            if (!r.ok) return;
            d = await r.json();
        } catch { return; }
        if (!d?.available) return;

        const clearBtn = document.getElementById('nb-cmd-output-clear');
        const bar      = document.getElementById('nb-cmd-output-bar');
        if (!clearBtn || !bar) return;

        const failed = Number(d.failed) > 0;
        const badge  = document.createElement('span');
        badge.id        = 'nb-test-badge';
        badge.className = 'nb-test-badge' + (failed ? ' nb-test-badge--fail' : '') + (d.stale ? ' nb-test-badge--stale' : '');
        badge.textContent = `${failed ? '⚠' : '✓'} ${d.passed}/${d.total}`;
        const bits = [`tests: ${d.passed}/${d.total} passed${d.failed ? `, ${d.failed} failed` : ''}`];
        if (d.ran)    bits.push(`ran ${String(d.ran).replace('T', ' ')}`);
        if (d.commit) bits.push(`against ${d.commit}`);
        if (d.stale)  bits.push(`app now at ${d.current}${d.behind ? ` (${d.behind} commit${d.behind === 1 ? '' : 's'} ahead)` : ''} — re-run`);
        badge.title = bits.join(' · ');
        if (target) {
            badge.classList.add('nb-test-badge--link');
            badge.addEventListener('click', () => NbMain.openNote(target));
        }
        bar.insertBefore(badge, clearBtn);
        bar.hidden = false;
    }

    // If unloaded inline spans remain after a TOC build, mark the TOC as partial
    // so the user knows more entries will appear as lazy chapters load.
    function _markTocPartial(container) {
        const toc = document.getElementById('nb-toc-bar');
        if (!toc) return;
        const pending = container.querySelectorAll(_INLINE_PENDING).length;
        toc.classList.toggle('nb-toc-partial', pending > 0);
    }

    // Debounced TOC rebuild — safe to call multiple times (lazy chapter loads call it
    // repeatedly; the 400 ms window collapses bursts into a single rebuild).
    function _scheduleTocRebuild(container, note) {
        clearTimeout(container._tocRebuildTimer);
        container._tocRebuildTimer = setTimeout(() => {
            if (!container.querySelector('.nb-rendered')) return;
            // The toc codeblock (FM strip or body fence) snapshots headings when it
            // renders, so refresh it once chapters land. Only blocks that have rendered
            // (a collapsed lazy FM block renders fresh on expand), not ones inside a chapter.
            const tocRenderer = NbWeb.getCodeblockRenderer?.('toc');
            if (tocRenderer?.renderOne) {
                for (const el of document.querySelectorAll(
                        '#nb-fm-blocks .nb-toc-block[data-toc-rendered], #nb-preview-content .nb-toc-block[data-toc-rendered]')) {
                    if (el.closest('.nb-inline-content')) continue;
                    tocRenderer.renderOne(el);
                }
                return;
            }
            _buildToc(container, note);
            _markTocPartial(container);
        }, 400);
    }

    // Listen for the completion signals and schedule a TOC rebuild.
    //
    //   nb-inlines-settled — fired by _resolveInlineQueries after the eager sequential
    //     loop finishes; lazy chapters each call _scheduleTocRebuild directly via
    //     _deferInlineInclude so the TOC stays current as the user scrolls.
    //   nb-tests-settled   — fallback for toc:true notes with no inline includes.
    //
    // The MutationObserver approach was replaced because it debounced on every DOM
    // mutation, fired multiple times per render, and caused a CPU-loop bug.
    function _watchInlineTocRebuild(container, note) {
        if (!container.querySelector('.nb-rendered')) return;

        // A body check that warns in place (its own heading included) changes what the TOC should
        // list -- in this note or a chapter -- so rebuild then too. Bubbles from chapters; dropped
        // on the next navigation (the container outlives the note).
        container.addEventListener('nb-checks-rendered', () => _scheduleTocRebuild(container, note),
                                   { signal: _renderAbort.signal });
        if (container.querySelector(_INLINE_PENDING)) {
            _whenInlinesSettled(container).then(() => _scheduleTocRebuild(container, note));
        } else {
            container.addEventListener('nb-tests-settled', () => {
                _scheduleTocRebuild(container, note);
            }, { once: true });
        }
    }

    // ── Encrypted note decrypt/render ──────────────────────────────────────

    async function _decryptAndRender(note, container, decryptedContent) {
        if (decryptedContent === undefined) {
            container.innerHTML = '<div style="padding:40px;color:var(--text-muted)">Decrypting…</div>';
            try {
                const r = await fetch('/api/note/decrypt', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    body: JSON.stringify({selector: note.selector, password: _encPassword})
                });
                if (r.status === 401) {
                    _encPassword = null;
                    renderPreview(note);   // re-render → shows lock prompt
                    return;
                }
                const d = await r.json();
                decryptedContent = d.content;
            } catch(e) {
                container.innerHTML = `<div style="padding:40px;color:var(--red)">Decrypt error: ${_esc(String(e))}</div>`;
                return;
            }
        }

        if (_encPendingEdit) {
            _encPendingEdit = false;
            _editing = true;
            _startEditSession(_activeSelector);
            _setPaneMode('edit');
            _populateEditor(_activeSelector, decryptedContent, _saveEncryptedNote);
            return;
        }

        container.innerHTML = `<div class="nb-rendered">${_renderMarkdown(decryptedContent, _activeSelector)}</div>`;
        _finishRendered(container, note);
    }

    // ── Annotation footnote ────────────────────────────────────────────────

    const _NO_ANNOTATION_TYPES = new Set();
    function _setExtrasAnnotationHint(hasAnnotation) {
        const btn = document.getElementById('nb-extras-btn');
        if (!btn) return;
        if (hasAnnotation) btn.dataset.hasAnnotation = '1';
        else delete btn.dataset.hasAnnotation;
    }

    function _appendAnnotation(container, note) {
        if (_NO_ANNOTATION_TYPES.has(note.meta?.type)) return;
        _setExtrasAnnotationHint(!!note.annotation);
        const foot = document.createElement('div');
        foot.className = 'nb-annotation-foot';
        container.appendChild(foot);
        _renderAnnotationFoot(foot, note, note.annotation || null);
    }

    function _annBodyText(raw) {
        // Strip YAML frontmatter block from annotation text before display.
        // The raw sidecar content is shown as-is in the editor; display strips FM.
        if (!raw) return raw;
        const m = raw.match(/^---\n[\s\S]*?\n---\n?([\s\S]*)$/);
        return m ? m[1].trim() : raw;
    }

    // Annotation sidecar frontmatter is first-class data (not just an editor
    // convenience) -- e.g. accounting fields like unit:/cost per: on a cast or
    // location note's own sidecar. _annBodyText above strips it from the body
    // render on purpose (it's not prose), but stripping must not mean hiding:
    // this parses it back out so _renderAnnotationFoot can display it as its
    // own block, below the body, same as any other note's FM fallback. Simple
    // flat key: value pairs only -- matches how these sidecars are actually
    // authored; not a general YAML parser.
    function _parseAnnotationFm(raw) {
        if (!raw) return null;
        const m = raw.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/);
        if (!m) return null;
        const meta = {};
        for (const line of m[1].split('\n')) {
            const km = line.match(/^([A-Za-z0-9_ -]+):\s?(.*)$/);
            if (km) meta[km[1].trim()] = km[2].trim() || null;
        }
        return Object.keys(meta).length ? meta : null;
    }

    function _renderAnnotationFoot(foot, note, text) {
        if (text) {
            const displayText = _annBodyText(text);
            const annFm       = _parseAnnotationFm(text);
            foot.innerHTML = `
                <div class="nb-ann-bar">
                    <span class="nb-ann-label">📝 Annotation</span>
                    <span class="nb-ann-actions">
                        <button class="nb-ann-edit-btn nb-tw-btn nb-action-write">Edit</button>
                        <button class="nb-ann-del-btn nb-tw-btn nb-action-write">Delete</button>
                    </span>
                </div>
                <div class="nb-ann-body nb-rendered">${_renderMarkdown(displayText)}</div>
                ${annFm ? _renderFmFallback(annFm, 'nb-ann-fm') : ''}`;

            _enrichRendered(foot.querySelector('.nb-ann-body'), note);
            foot.querySelector('.nb-ann-edit-btn').addEventListener('click', () =>
                _editAnnotation(foot, note, text));
            foot.querySelector('.nb-ann-del-btn').addEventListener('click', () =>
                _deleteAnnotation(foot, note));
            _appendFmEditBtn(foot.querySelector('.nb-ann-actions'), note);
        } else {
            foot.innerHTML = `
                <div class="nb-ann-bar nb-ann-empty">
                    <button class="nb-ann-add-btn nb-tw-btn">+ Add annotation</button>
                </div>`;
            foot.querySelector('.nb-ann-add-btn').addEventListener('click', async () => {
                let initial = '';
                try {
                    const r = await fetch(`/api/note/annotation-template?selector=${encodeURIComponent(note.selector)}`);
                    if (r.ok) { const d = await r.json(); initial = d.content || ''; }
                } catch { /* no template — start empty */ }
                _editAnnotation(foot, note, initial);
            });
            _appendFmEditBtn(foot.querySelector('.nb-ann-bar'), note);
        }
    }

    function _editAnnotation(foot, note, current) {
        foot.hidden = true;

        const wrap    = document.getElementById('nb-ann-editor-wrap');
        const ta      = document.getElementById('nb-ann-editor');
        const pane    = document.getElementById('nb-preview-pane');
        const content = document.getElementById('nb-preview-content');

        // Restore saved split height (fallback to CSS 50%)
        const savedH = localStorage.getItem('nb-ann-split-h');
        if (savedH) content.style.flexBasis = savedH + 'px';

        ta.value = current || '';
        wrap.hidden = false;
        pane.classList.add('nb-ann-editing');
        ta.focus();
        ta.setSelectionRange(ta.value.length, ta.value.length);

        function _close(savedText) {
            wrap.hidden = true;
            pane.classList.remove('nb-ann-editing');
            content.style.flexBasis = '';
            foot.hidden = false;
            document.getElementById('nb-ann-save-btn').textContent = _t('btn_save');
            _renderAnnotationFoot(foot, note, savedText !== undefined ? savedText : (current || null));
        }

        document.getElementById('nb-ann-cancel-btn').onclick = () => _close(undefined);

        document.getElementById('nb-ann-save-btn').onclick = async () => {
            const body = ta.value.trim();
            const sb   = document.getElementById('nb-ann-save-btn');
            sb.textContent = _t('status_saving');
            try {
                const r = await fetch(`/api/note/annotate?selector=${encodeURIComponent(note.selector)}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ content: body }),
                });
                const d = await r.json();
                if (d.ok) { _bustCache(note.selector); _setExtrasAnnotationHint(!!d.annotation); _close(d.annotation); }
                else { sb.textContent = _t('btn_save'); alert('✗ ' + (d.error || 'failed')); }
            } catch(e) { sb.textContent = _t('btn_save'); alert('✗ ' + e.message); }
        };
    }

    async function _deleteAnnotation(foot, note) {
        if (!confirm('Delete annotation?')) return;
        try {
            await fetch(`/api/note/annotate?selector=${encodeURIComponent(note.selector)}`,
                { method: 'DELETE' });
            _bustCache(note.selector);
            _setExtrasAnnotationHint(false);
            _renderAnnotationFoot(foot, note, null);
        } catch(e) { /* silent */ }
    }

    // ── Config dotfile renderer ────────────────────────────────────────────────
    // Triggered for type:dotfile notes with a config: FM field.
    // Renders an editable form for known config fields, followed by body content.

    function _cfgTagColorRow(tag, color) {
        return `<div class="nb-cfg-tc-row">
            <input class="nb-cfg-text nb-cfg-tc-name" type="text" value="${_esc(tag)}" placeholder="tag">
            <input class="nb-cfg-color" type="color" value="${_esc(/^#[0-9a-f]{6}$/i.test(color) ? color : '#888888')}">
            <button type="button" class="nb-cfg-tc-del nb-tw-btn">×</button>
        </div>`;
    }

    function _configFmToContent(meta, body) {
        const lines = ['---'];
        const ORDER = ['type', 'title', 'date', 'access', 'pinned', 'prepend_date', 'check', 'tag_color'];
        const handled = new Set();
        function emitYaml(key, v, indent) {
            const pad = ' '.repeat(indent);
            if (v === null || v === undefined) {
                lines.push(`${pad}${key}:`);
            } else if (Array.isArray(v)) {
                const items = v.map(item => {
                    const s = String(item);
                    return (s.includes(',') || s.includes(':') || s.includes('#') || s.includes('"') || s.startsWith(' ') || s.endsWith(' '))
                        ? `"${s.replace(/"/g, '\\"')}"` : s;
                });
                lines.push(`${pad}${key}: [${items.join(', ')}]`);
            } else if (typeof v === 'boolean') {
                lines.push(`${pad}${key}: ${v}`);
            } else if (typeof v === 'object') {
                lines.push(`${pad}${key}:`);
                for (const [k, cv] of Object.entries(v)) emitYaml(k, cv, indent + 2);
            } else {
                // Quote strings containing : or # to be safe
                const s = String(v);
                const needsQuote = s.includes(':') || s.includes('#') || s.includes('"') || s.startsWith(' ') || s.endsWith(' ');
                lines.push(`${pad}${key}: ${needsQuote ? `"${s.replace(/"/g, '\\"')}"` : s}`);
            }
        }
        function emit(key, v) { emitYaml(key, v, 0); }
        for (const key of ORDER) {
            if (key in meta) { emit(key, meta[key]); handled.add(key); }
        }
        for (const [key, val] of Object.entries(meta)) {
            if (!handled.has(key)) emit(key, val);
        }
        lines.push('---');
        if (body && body.trim()) lines.push('', body.trim());
        return lines.join('\n') + '\n';
    }

    async function _saveConfigForm(form, note, statusEl) {
        const meta = { ...note.meta };

        const access = form.querySelector('[name=access]').value;
        if (access) meta.access = access; else delete meta.access;

        const pinned = form.querySelector('[name=pinned]').value.trim();
        if (pinned) meta.pinned = pinned; else delete meta.pinned;

        const pd = form.querySelector('[name=prepend_date]').value;
        if (pd === '') delete meta.prepend_date;
        else meta.prepend_date = (pd === 'true');

        const checksText = form.querySelector('[name=check]').value.trim();
        if (checksText) meta.check = checksText.split(/\s+/).filter(Boolean);
        else delete meta.check;

        const tcRows = [...form.querySelectorAll('.nb-cfg-tc-row')];
        if (tcRows.length) {
            const tc = {};
            tcRows.forEach(r => {
                const t = r.querySelector('.nb-cfg-tc-name').value.trim();
                const c = r.querySelector('.nb-cfg-color').value;
                if (t) tc[t] = c;
            });
            if (Object.keys(tc).length) meta.tag_color = tc; else delete meta.tag_color;
        } else {
            delete meta.tag_color;
        }

        const newContent = _configFmToContent(meta, note.body);
        statusEl.textContent = 'Saving…';
        form.querySelector('.nb-cfg-save-btn').disabled = true;
        try {
            const r = await fetch('/api/note', {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ selector: note.selector, content: newContent }),
            });
            const d = await r.json();
            if (d.success) {
                NbMain.bustNoteCache(note.selector);
                NbWeb.bustNotebookConfigCache(note.notebook);
                statusEl.textContent = 'Saved';
                setTimeout(() => { statusEl.textContent = ''; }, 2000);
            } else {
                statusEl.textContent = '✗ ' + (d.stderr || d.error || 'failed');
            }
        } catch(e) {
            statusEl.textContent = '✗ ' + e.message;
        } finally {
            form.querySelector('.nb-cfg-save-btn').disabled = false;
        }
    }

    function _buildConfigForm(container, note) {
        const m  = note.meta || {};
        const pm = note.parent_meta || {};   // inherited from parent chain
        const ACCESS = ['', 'guest', 'user', 'office', 'admin'];

        function _wireHint(el, ownVal, inheritedRaw, sourcePath) {
            const hint = el.parentElement.querySelector('.nb-cfg-hint');
            if (!hint) return;
            const hasInherited = inheritedRaw !== undefined && inheritedRaw !== null;
            const row = el.closest('.nb-cfg-row');
            function update() {
                const cur = el.value.trim ? el.value.trim() : el.value;
                const inheriting = hasInherited && (!cur || cur === '');
                if (inheriting) {
                    hint.textContent = sourcePath || 'inherited';
                    hint.className = 'nb-cfg-hint nb-cfg-hint-inherit';
                    row?.classList.add('nb-cfg-row--inherited');
                } else {
                    hint.textContent = '';
                    hint.className = 'nb-cfg-hint';
                    row?.classList.remove('nb-cfg-row--inherited');
                }
            }
            el.addEventListener('input',  update);
            el.addEventListener('change', update);
            update();
        }

        function row(label, ctrl, hint = '') {
            const hintHtml = hint !== false ? `<span class="nb-cfg-hint"></span>` : '';
            return `<div class="nb-cfg-row">
                <span class="nb-cfg-label" data-xref-heading="${_esc(label)}">${_esc(label)}</span>
                <div class="nb-cfg-ctrl">${ctrl}${hintHtml}</div>
            </div>`;
        }

        // access
        const accessInherit = pm.access || '(inherit)';
        const accessSel = `<select class="nb-cfg-select" name="access">${
            ACCESS.map(v => `<option value="${v}"${(m.access ?? '') === v ? ' selected' : ''}>${v || accessInherit}</option>`).join('')
        }</select>`;

        // prepend_date — tristate
        const pdCur = m.prepend_date === undefined || m.prepend_date === null ? '' : String(m.prepend_date);
        const pdInherit = pm.prepend_date !== undefined && pm.prepend_date !== null ? String(pm.prepend_date) : '(inherit)';
        const pdSel = `<select class="nb-cfg-select" name="prepend_date">${
            [['', pdInherit], ['true', 'true'], ['false', 'false']]
                .map(([v, l]) => `<option value="${v}"${pdCur === v ? ' selected' : ''}>${l}</option>`).join('')
        }</select>`;

        // check
        const checksVal      = Array.isArray(m.check) ? m.check.join(' ') : (m.check || '');
        const checksInherited = Array.isArray(pm.check) ? pm.check.join(' ') : (pm.check || '');
        const checksCtrl = `<input class="nb-cfg-text" type="text" name="check" value="${_esc(checksVal)}" placeholder="${_esc(checksInherited)}">`;

        // tag_color
        const tc = (m.tag_color && typeof m.tag_color === 'object') ? m.tag_color : {};
        const tcHtml = Object.entries(tc).map(([t, c]) => _cfgTagColorRow(t, c)).join('');
        const tcCtrl = `<div class="nb-cfg-tc-list">${tcHtml}</div>
            <button type="button" class="nb-cfg-tc-add nb-tw-btn">+ tag color</button>`;

        const bodyHtml = note.body
            ? `<div class="nb-cfg-body nb-rendered">${_renderMarkdown(note.body, note.selector)}</div>`
            : '';

        const effAccess = note.effective_access || '';
        const accessMeta = effAccess
            ? `<span class="nb-cfg-meta-item">access: ${_esc(effAccess)}</span>`
            : '';
        const headerBar = `<div class="nb-cfg-meta">
            <span class="nb-cfg-meta-item nb-cfg-meta-sel">${_esc(note.selector)}</span>
            <span class="nb-cfg-meta-item">modified ${_esc(note.mtime || '')}</span>
            ${accessMeta}
        </div>`;

        container.innerHTML = `<div class="nb-config-form">
            ${headerBar}
            <div class="nb-cfg-fields">
                ${row('access',       accessSel)}
                ${row('pinned',       `<input class="nb-cfg-text" type="text" name="pinned" value="${_esc(m.pinned || '')}" placeholder="filename.md">`)}
                ${row('prepend_date', pdSel)}
                ${row('check',        checksCtrl)}
                ${row('tag_color',    tcCtrl, false)}
            </div>
            <div class="nb-cfg-actions nb-form-actions">
                <button type="button" class="nb-cfg-save-btn nb-tool-btn nb-btn-primary">Save</button>
                <span class="nb-cfg-status"></span>
            </div>
        </div>${bodyHtml}`;

        const form = container.querySelector('.nb-config-form');

        // Wire inherited hints
        const pms = note.parent_meta_sources || {};
        _wireHint(form.querySelector('[name=access]'),       m.access,       pm.access,       pms.access);
        _wireHint(form.querySelector('[name=pinned]'),       m.pinned,       pm.pinned,       pms.pinned);
        _wireHint(form.querySelector('[name=prepend_date]'), m.prepend_date, pm.prepend_date, pms.prepend_date);
        _wireHint(form.querySelector('[name=check]'),        m.check,        pm.check,        pms.check);

        // Wire tag-color rows
        form.querySelectorAll('.nb-cfg-tc-row').forEach(r =>
            r.querySelector('.nb-cfg-tc-del').addEventListener('click', () => { r.remove(); NbWeb.formDirty(form); }));

        form.querySelector('.nb-cfg-tc-add').addEventListener('click', () => {
            const list = form.querySelector('.nb-cfg-tc-list');
            const div = document.createElement('div');
            div.innerHTML = _cfgTagColorRow('', '#888888');
            const newRow = div.firstElementChild;
            newRow.querySelector('.nb-cfg-tc-del').addEventListener('click', () => { newRow.remove(); NbWeb.formDirty(form); });
            list.appendChild(newRow);
            newRow.querySelector('.nb-cfg-tc-name').focus();
        });

        form.querySelector('.nb-cfg-save-btn').addEventListener('click', () =>
            _saveConfigForm(form, note, form.querySelector('.nb-cfg-status')));
        NbWeb.formKeys(form, form.querySelector('.nb-cfg-save-btn'), null);

        const bodyEl = container.querySelector('.nb-cfg-body');
        if (bodyEl) _enrichRendered(bodyEl, note);
    }

    // ── fm-edit panel (toolbar button → panel below toolbar) ──────
    // Footer placement code preserved below but dormant — see _appendFmEditBtn.

    async function _toggleFmEditPanel(note, btn) {
        const panel = document.getElementById('nb-fm-edit-panel');
        if (!panel) return;
        const close = () => { panel.hidden = true; btn.classList.remove('nb-active'); };
        if (!panel.hidden) { close(); return; }
        btn.disabled = true;
        try {
            const fu = NbWeb.fmUtils;
            if (!fu?.form) throw new Error('fmUtils not loaded — codeblocks plugin missing?');
            await fu.form(panel, note.selector, close);   // shared with the fm block's edit form
            panel.hidden = false;
            btn.classList.add('nb-active');
        } catch(e) {
            panel.innerHTML = `<span class="nb-hl-error">⚠ ${_esc(e.message)}</span>`;
            panel.hidden = false;
        } finally {
            btn.disabled = false;
        }
    }

    // DORMANT — footer placement; kept for reference.
    // Call _appendFmEditBtn(barEl, note) to re-enable per-note footer buttons.
    function _appendFmEditBtn(/*bar, note*/) { /* dormant */ }

    // Walk text nodes in `root` and wrap 7-8-hex-char tokens as clickable uuid refs.
    // Skips code BLOCKS (pre) and links, but intentionally walks inline <code> spans
    // because nb uuid8 refs are typically written as `678d16d1` backtick style.
    function _wrapUuids(root) {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
            acceptNode(node) {
                let p = node.parentElement;
                while (p && p !== root) {
                    if (['PRE','A','SCRIPT','STYLE'].includes(p.tagName))
                        return NodeFilter.FILTER_REJECT;
                    p = p.parentElement;
                }
                return /\b[a-f0-9]{7,8}\b/i.test(node.textContent)
                    ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_SKIP;
            }
        });
        const nodes = [];
        let n;
        while ((n = walker.nextNode())) nodes.push(n);
        nodes.forEach(node => {
            const parts = node.textContent.split(/\b([a-f0-9]{7,8})\b/i);
            if (parts.length < 3) return;
            const frag = document.createDocumentFragment();
            parts.forEach((part, i) => {
                if (i % 2 === 1) {
                    const span = document.createElement('span');
                    span.className = 'nb-uuid-ref';
                    span.dataset.uuid = part;
                    span.textContent = part;
                    frag.appendChild(span);
                } else if (part) {
                    frag.appendChild(document.createTextNode(part));
                }
            });
            node.parentNode.replaceChild(frag, node);
        });
    }

    async function _showInfoPopover(e, uuid) {
        e.stopPropagation();
        document.querySelector('.nb-info-popover')?.remove();

        const pop = document.createElement('div');
        pop.className = 'nb-info-popover';
        pop.textContent = _t('status_loading');

        // Initial position: below element, left-aligned
        const rect = e.target.getBoundingClientRect();
        pop.style.top  = (rect.bottom + 6) + 'px';
        pop.style.left = rect.left + 'px';
        document.body.appendChild(pop);

        // Smart repositioning: flip up if below viewport, flip left if off right edge
        const pr = pop.getBoundingClientRect();
        if (pr.right > window.innerWidth - 8)
            pop.style.left = Math.max(8, rect.right - pr.width) + 'px';
        if (pr.bottom > window.innerHeight - 8)
            pop.style.top = Math.max(8, rect.top - pr.height - 6) + 'px';

        try {
            const isNbSelector = /^[a-z][a-z0-9_-]*:/.test(uuid);
            if (isNbSelector) {
                const r = await fetch('/api/run?cmd=info&selector=' + encodeURIComponent(uuid));
                const d = await r.json();
                pop.textContent = d.output || d.stderr || '(no output)';
            } else {
                // Try Taskwarrior first, then git commit, then nb info
                const tw = await fetch('/api/task-info?uuid=' + encodeURIComponent(uuid));
                const td = await tw.json();
                if (td.output) {
                    pop.textContent = td.output;
                } else {
                    const gr = await fetch('/api/git/show?hash=' + encodeURIComponent(uuid));
                    const gd = await gr.json();
                    if (gd.text) {
                        pop.textContent = gd.text + (gd.repo ? `\n\n(${gd.repo})` : '');
                    } else {
                        const r2 = await fetch('/api/run?cmd=info&selector=' + encodeURIComponent(uuid));
                        const d2 = await r2.json();
                        pop.textContent = d2.output || '(no match found)';
                    }
                }
            }
        } catch(err) {
            pop.textContent = 'Error: ' + err;
        }

        // Reposition vertically after content is known (height may have changed)
        const pr2 = pop.getBoundingClientRect();
        if (pr2.bottom > window.innerHeight - 8)
            pop.style.top = Math.max(8, rect.top - pr2.height - 6) + 'px';

        function dismiss(ev) {
            if (!pop.contains(ev.target)) {
                pop.remove();
                document.removeEventListener('click', dismiss, true);
            }
        }
        setTimeout(() => document.addEventListener('click', dismiss, true), 0);
    }

    function _highlightTerms(container, query) {
        if (!query || !container) return;
        const terms = query.match(/"[^"]+"|#\S+|\S+/g) || [];
        if (!terms.length) return;
        const escaped = terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
        const re = new RegExp(`(${escaped.join('|')})`, 'gi');

        const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
        const nodes = [];
        let node;
        while ((node = walker.nextNode())) nodes.push(node);

        nodes.forEach(textNode => {
            const text = textNode.nodeValue;
            if (!re.test(text)) { re.lastIndex = 0; return; }
            re.lastIndex = 0;
            const frag = document.createDocumentFragment();
            let last = 0, m;
            while ((m = re.exec(text)) !== null) {
                if (m.index > last) frag.appendChild(document.createTextNode(text.slice(last, m.index)));
                const mark = document.createElement('mark');
                mark.className = 'nb-highlight';
                mark.textContent = m[0];
                frag.appendChild(mark);
                last = m.index + m[0].length;
            }
            if (last < text.length) frag.appendChild(document.createTextNode(text.slice(last)));
            textNode.parentNode.replaceChild(frag, textNode);
        });
    }

    async function _addIncludeLinks(container, note) {
        const spans = [...container.querySelectorAll('code.language-ledger .token.keyword')];
        for (const span of spans) {
            const text = span.textContent;
            if (!text.startsWith('include ')) continue;
            const incPath = text.slice('include '.length).trim();
            if (!incPath) continue;
            try {
                const d = await fetch(
                    `/api/hledger/resolve-include?selector=${encodeURIComponent(note.selector)}&path=${encodeURIComponent(incPath)}`
                ).then(r => r.json());
                if (!d.selector) continue;
                const sel = d.selector;
                const link = document.createElement('span');
                link.className = 'nb-include-link' + (d.exists ? '' : ' nb-include-missing');
                link.title     = d.exists ? `Open ${sel}` : `Not found: ${sel}`;
                link.textContent = incPath;
                link.addEventListener('click', () => openNote(sel));
                span.textContent = 'include ';
                span.appendChild(link);
            } catch (_) {}
        }
    }

    // One empty row after the last data row: before the footer of a template grid, else at the end.
    function _csvAddRow(wrap) {
        const host = wrap.querySelector('.nb-csv-block');
        const ws = host?._csvSheet;
        if (!ws) return;
        const footer = parseInt(host.dataset.csvFooterCount || '0', 10);
        const dataCount = ws.getData().length - footer;
        if (footer > 0) ws.insertRow(1, dataCount, true);
        else ws.insertRow(1);
        const count = wrap.querySelector('.nb-csv-count');
        if (count) count.textContent = String(dataCount + 1);
    }

    let _lastCsvWrap = null;

    // One Save saves every grid in the note, so an edit in any grid brightens them all, and a
    // save dims them all (NbWeb.formDirty). An empty row from + isn't saved, so it doesn't count.
    // Top-level callbacks, not in worksheets[] (see _sheetInitGrid).
    // _csvDirty also makes openNote ask before leaving (unsaved grid edits used to vanish).
    let _csvDirty = false;
    function _csvSetDirty(dirty) {
        _csvDirty = dirty;
        document.querySelectorAll('#nb-preview-content .nb-csv-save-btn').forEach(b => NbWeb.formDirty(b, dirty));
    }
    const _csvDirtyHooks = {
        onchange:    () => _csvSetDirty(true),
        ondeleterow: () => _csvSetDirty(true),
        onundo:      () => _csvSetDirty(true),
        onredo:      () => _csvSetDirty(true),
    };
    document.addEventListener('keydown', e => {
        if (e.key !== 'Enter' || !(e.ctrlKey || e.metaKey) || !_lastCsvWrap?.isConnected) return;
        const a = document.activeElement;
        if (a && a !== document.body && !_lastCsvWrap.contains(a)) return;
        const save = _lastCsvWrap.querySelector('.nb-csv-save-btn');
        if (!save || save.hidden) return;
        e.preventDefault(); e.stopPropagation();
        save.click();
    });

    // A grid in a chapter pulled in with {{inline:}} belongs to that chapter's note, which Save here
    // can't save: no Save on it (open the chapter to edit it).
    function _csvNoSaveInChapter(placeholder, wrap) {
        if (!placeholder.closest('.nb-inline-content')) return;
        const save = wrap.querySelector('.nb-csv-save-btn');
        if (save) save.hidden = true;
        const add = wrap.querySelector('.nb-csv-add-btn');
        if (add) add.hidden = true;
        wrap.title = 'Open this chapter to edit its table';
    }

    function _buildCsvBarblock(label, rowCount, blockIdx, addBtnFn) {
        const wrap = document.createElement('div');
        wrap.className = 'nb-csv-wrap';

        const hdr = document.createElement('div');
        hdr.className = 'nb-barblock nb-csv-header';

        const icon = document.createElement('span');
        icon.className = 'nb-cb-icon';
        icon.textContent = 'CSV';
        icon.setAttribute('aria-label', 'csv');
        hdr.appendChild(icon);

        const meta = document.createElement('span');
        meta.className = 'nb-csv-meta';
        meta.innerHTML = `<span class="nb-csv-name">${_esc(label)}</span> <span class="nb-csv-count">${rowCount}</span>`;
        hdr.appendChild(meta);

        const acts = document.createElement('span');
        acts.className = 'nb-barblock-acts';

        // + adds a row (above a template's footer). It used to be drawn only for template grids,
        // and with no handler there, so it did nothing (2026-10-14, e2e form-actions.spec.js).
        const addBtn = document.createElement('button');
        addBtn.className = 'nb-tw-btn nb-csv-add-btn nb-block-act';
        addBtn.title = 'Add a row';
        addBtn.textContent = '+';
        addBtn.addEventListener('click', e => { e.stopPropagation(); addBtnFn ? addBtnFn(addBtn) : _csvAddRow(wrap); });
        acts.appendChild(addBtn);

        // A labelled, coloured Save like the editor's (it was a bare ↓, easy to miss; 2026-10-14);
        // Ctrl+Enter in the grid saves too. Escape stays the grid's (it leaves a cell).
        const saveBtn = document.createElement('button');
        saveBtn.className = 'nb-tool-btn nb-btn-primary nb-csv-save-btn nb-clean';
        saveBtn.title = 'Save every table in this note (Ctrl+Enter)';
        saveBtn.textContent = _t('btn_save');
        saveBtn.addEventListener('click', e => { e.stopPropagation(); _saveCsvBlocks(saveBtn); });
        acts.appendChild(saveBtn);
        hdr.appendChild(acts);
        wrap.appendChild(hdr);
        // The grid keeps focus on the page itself, so a key never passes through this block:
        // Ctrl+Enter goes to the grid last clicked in, while nothing else has focus.
        wrap.addEventListener('mousedown', () => { _lastCsvWrap = wrap; });

        const collapseKey = `nb-collapse:nb-csv-wrap:${blockIdx}`;
        if (localStorage.getItem(collapseKey) === '1') wrap.classList.add('nb-collapsed');
        hdr.addEventListener('click', e => {
            if (acts.contains(e.target)) return;
            const collapsed = wrap.classList.toggle('nb-collapsed');
            collapsed ? localStorage.setItem(collapseKey, '1') : localStorage.removeItem(collapseKey);
        });

        const body = document.createElement('div');
        body.className = 'nb-csv-body';
        wrap.appendChild(body);

        return { wrap, body, meta };
    }

    // Width-by-content instead of a flat guess -- a 'notes' column and a 'yes/no'
    // column have nothing in common, so one fixed width always over- or under-shoots.
    const _CSV_CHAR_PX = 7, _CSV_PAD_PX = 24, _CSV_MIN_PX = 60, _CSV_MAX_PX = 400;

    // headerRow may be [] (the standalone .csv file editor has no header-row concept --
    // every row is data) -- column count then comes from the widest data row instead.
    function _csvColumnWidths(rows, headerRow = []) {
        const count = Math.max(headerRow.length, ...rows.map(r => r.length), 1);
        const widths = [];
        for (let i = 0; i < count; i++) {
            let maxLen = String(headerRow[i] ?? '').length;
            for (const row of rows) {
                const cell = row[i];
                if (cell != null) maxLen = Math.max(maxLen, String(cell).length);
            }
            widths.push(Math.min(_CSV_MAX_PX, Math.max(_CSV_MIN_PX, maxLen * _CSV_CHAR_PX + _CSV_PAD_PX)));
        }
        return widths;
    }

    function _csvAutoColumns(headerRow, dataRows) {
        return _csvColumnWidths(dataRows, headerRow).map((width, i) => ({ title: headerRow[i], width, wordWrap: true }));
    }

    function _renderCsvBlocks(container) {
        const blocks     = [...container.querySelectorAll('pre > code.language-csv')];
        const tmplBlocks = [...container.querySelectorAll('.nb-csv-tmpl-pending')];
        if (!blocks.length && !tmplBlocks.length) return;

        let blockIdx = 0;

        blocks.forEach(code => {
            const pre = code.parentElement;
            const raw = code.textContent.trim();
            const allRows = raw.split('\n')
                .filter(r => r.trim() !== '')
                .map(r => r.split(',').map(cell => cell.replace(/^"|"$/g, '').replace(/""/g, '"')));

            const [headerRow = [], ...dataRows] = allRows;
            const columns = _csvAutoColumns(headerRow, dataRows);

            const { wrap, body } = _buildCsvBarblock('csv', dataRows.length, blockIdx++, undefined);
            _csvNoSaveInChapter(pre, wrap);

            const host = document.createElement('div');
            host.className = 'nb-csv-block';
            host.dataset.csvHeaders = JSON.stringify(headerRow);
            body.appendChild(host);
            pre.replaceWith(wrap);

            const jssP = jspreadsheet(host, {
                worksheets: [{
                    data: dataRows.length ? dataRows : [Array(Math.max(headerRow.length, 1)).fill('')],
                    columns: columns.length ? columns : undefined,
                }],
                ..._csvDirtyHooks,
            });
            host._csvSheet = Array.isArray(jssP) ? jssP[0] : (jssP?.worksheets?.[0] ?? jssP);
        });

        tmplBlocks.forEach(pending => _renderCsvTmplBlock(pending, blockIdx++));
    }

    async function _renderCsvTmplBlock(pending, blockIdx) {
        const token      = pending.dataset.token;
        const bodyText   = decodeURIComponent(pending.dataset.content || '');
        const dataRows   = bodyText.split('\n')
            .filter(r => r.trim() !== '')
            .map(r => r.split(',').map(cell => cell.replace(/^"|"$/g, '').replace(/""/g, '"')));

        const { wrap, body, meta } = _buildCsvBarblock(token, dataRows.length, blockIdx, null);
        _csvNoSaveInChapter(pending, wrap);
        pending.replaceWith(wrap);

        let headerRow = [], footerRows = [];
        try {
            const r = await fetch(`/api/lib/csv-template?name=${encodeURIComponent(token)}`);
            if (!r.ok) throw new Error((await r.json()).error || r.status);
            const d = await r.json();
            // A template saved from a spreadsheet has trailing commas on every row (`contents,,`) and
            // often empty `,,` rows: blank rows go, and the sentinel is `contents` plus empty cells.
            // Before 2026-10-14 neither was handled and the footer never showed (csv-template.spec.js).
            const tmplRows = d.content.trim().split('\n')
                .map(r => r.split(',').map(cell => cell.replace(/^"|"$/g, '').replace(/""/g, '"')))
                .filter(r => r.some(cell => cell.trim() !== ''));
            const ci = tmplRows.findIndex(r => r[0].trim().toLowerCase() === 'contents'
                                            && r.slice(1).every(cell => cell.trim() === ''));
            if (ci >= 0) {
                headerRow  = tmplRows[0] || [];
                footerRows = tmplRows.slice(ci + 1);
            } else {
                headerRow = tmplRows[0] || [];
            }
            if (d.path) {
                const nameEl = meta.querySelector('.nb-csv-name');
                nameEl.classList.add('nb-csv-name-linked');
                nameEl.title = d.path;
                nameEl.addEventListener('click', e => { e.stopPropagation(); NbMain.openNote(d.path); });
            }
        } catch(e) {
            body.innerHTML = `<div style="padding:12px;color:var(--red)">Template error: ${_esc(String(e))}</div>`;
            return;
        }

        const host = document.createElement('div');
        host.className = 'nb-csv-block';
        host.dataset.csvToken       = token;
        host.dataset.csvHeaders     = JSON.stringify(headerRow);
        host.dataset.csvFooterCount = String(footerRows.length);
        body.appendChild(host);

        // Rewrite footer formula ranges to match actual data row count,
        // preventing circular references when the footer lands inside =SUM(X1:XN).
        const dataCount = Math.max(dataRows.length, 1);
        const adjustedFooter = footerRows.map(row => row.map(cell => {
            const s = String(cell);
            if (!s.startsWith('=')) return cell;
            return s.replace(/([A-Z]+)(\d+):([A-Z]+)(\d+)/g, (_, c1, r1, c2) =>
                r1 === '1' ? `${c1}1:${c2}${dataCount}` : `${c1}${r1}:${c2}${dataCount}`
            );
        }));

        const sheetData = [
            ...(dataRows.length ? dataRows : [Array(Math.max(headerRow.length, 1)).fill('')]),
            ...adjustedFooter,
        ];

        const jss = jspreadsheet(host, {
            worksheets: [{
                data: sheetData,
                columns: headerRow.length ? _csvAutoColumns(headerRow, sheetData) : undefined,
            }],
            ..._csvDirtyHooks,
        });
        // Normalise worksheet access across jspreadsheet v9 (array) and v10 (object)
        host._csvSheet = Array.isArray(jss) ? jss[0] : (jss?.worksheets?.[0] ?? jss);

        // Update count badge now that template and data are both known
        meta.querySelector('.nb-csv-count').textContent = dataRows.length;

        // CSV badge on the header acts as checklist trigger
        const badge = wrap.querySelector('.nb-cb-icon');
        if (badge) {
            badge.title = `Pick from ${token} catalog`;
            badge.style.cursor = 'pointer';
            badge.addEventListener('click', e => { e.stopPropagation(); _openCsvChecklist(badge, token, host, wrap); });
        }
    }

    function _parseCatalogFull(body) {
        const lines = body.split('\n');
        let i = 0, groups = [], curGroup = null;
        while (i < lines.length) {
            const line = lines[i];
            if (/^#+\s/.test(line)) {
                curGroup = { name: line.replace(/^#+\s*/, '').trim(), rows: [] };
                groups.push(curGroup);
                i++;
            } else if (line.startsWith('```csv')) {
                i++;
                const csvLines = [];
                while (i < lines.length && !lines[i].startsWith('```')) { csvLines.push(lines[i]); i++; }
                i++;
                const allRows = csvLines
                    .filter(l => l.trim() && l.trim().toLowerCase() !== 'contents')
                    .map(l => l.split(',').map(c => c.replace(/^"|"$/g, '').replace(/""/g, '"').trim()));
                if (allRows.length < 2) continue;
                if (!curGroup) { curGroup = { name: '', rows: [] }; groups.push(curGroup); }
                curGroup.rows.push(...allRows.slice(1).filter(r => r.some(c => c)));
            } else { i++; }
        }
        return groups;
    }

    async function _openCsvChecklist(trigger, token, host, wrap) {
        if (trigger._chkPop) { trigger._chkPop.remove(); trigger._chkPop = null; return; }
        const note = NbMain.activeNote();
        if (!note) return;
        const nb     = note.notebook || '';
        const sel    = note.selector || '';
        const rel    = sel.includes(':') ? sel.split(':').slice(1).join(':') : '';
        const folder = rel.includes('/') ? rel.split('/').slice(0, -1).join('/') : '';
        const origTitle = trigger.title;
        trigger.style.opacity = '0.5';
        try {
            const r = await fetch(`/api/csv/source?notebook=${encodeURIComponent(nb)}&folder=${encodeURIComponent(folder)}&token=${encodeURIComponent(token)}`);
            const d = await r.json();
            if (!d.found) { trigger.title = `No ${token} catalog found`; return; }
            const nd = await (await fetch(`/api/note?selector=${encodeURIComponent(d.selector)}`)).json();
            const groups = _parseCatalogFull(nd.body || '');

            const sheet       = host._csvSheet;
            const currentData = sheet ? sheet.getData() : [];
            const footerCount = parseInt(host.dataset.csvFooterCount || '0', 10);
            const dataRows    = currentData.slice(0, currentData.length - footerCount);
            const currentDescs = new Set(dataRows.map(r => (r[0] || '').trim()).filter(Boolean));

            const pop = _buildCsvChecklistPopup(groups, currentDescs, async selectedRows => {
                if (sheet) {
                    const footerData = currentData.slice(currentData.length - footerCount);
                    sheet.setData([...selectedRows, ...footerData]);
                    const countEl = wrap.querySelector('.nb-csv-count');
                    if (countEl) countEl.textContent = selectedRows.length;
                    await _saveCsvBlocks(null);
                }
                pop.remove(); trigger._chkPop = null;
            }, () => { pop.remove(); trigger._chkPop = null; });

            // Position: vertically centred on barblock, left offset ~160px to clear badge+token
            const wRect = wrap.getBoundingClientRect();
            const popH  = 340;
            const top   = Math.max(8, wRect.top + (wRect.height - popH) / 2);
            pop.style.top  = Math.min(top, window.innerHeight - popH - 8) + 'px';
            pop.style.left = (wRect.left + 160) + 'px';
            document.body.appendChild(pop);
            trigger._chkPop = pop;
            pop.querySelector('input')?.focus();

            setTimeout(() => {
                const onOut = e => { if (!pop.contains(e.target) && e.target !== trigger) { pop.remove(); trigger._chkPop = null; document.removeEventListener('click', onOut); } };
                document.addEventListener('click', onOut);
            }, 0);
        } catch(e) {
            trigger.title = `Error: ${e.message}`;
        } finally {
            trigger.style.opacity = '';
            trigger.title = origTitle;
        }
    }

    function _buildCsvChecklistPopup(groups, currentDescs, onSave, onCancel) {
        const pop = document.createElement('div');
        pop.className = 'nb-csv-cl-pop';
        const inner = document.createElement('div');
        inner.className = 'nb-csv-cl-inner';
        const checkboxes = [];

        for (const g of groups) {
            if (!g.rows.length) continue;
            if (g.name) {
                const gh = document.createElement('div');
                gh.className = 'nb-csv-cl-group';
                gh.textContent = g.name;
                inner.appendChild(gh);
            }
            for (const row of g.rows) {
                const desc = (row[0] || '').trim();
                if (!desc) continue;
                const lbl = document.createElement('label');
                lbl.className = 'nb-csv-cl-item';
                const cb = document.createElement('input');
                cb.type = 'checkbox';
                cb.checked = currentDescs.has(desc);
                checkboxes.push({ cb, row });
                const span = document.createElement('span');
                span.className = 'nb-csv-cl-desc';
                span.textContent = desc;
                lbl.append(cb, span);
                if (row[2]) {
                    const cost = document.createElement('span');
                    cost.className = 'nb-csv-cl-cost';
                    cost.textContent = row[2];
                    lbl.appendChild(cost);
                }
                inner.appendChild(lbl);
            }
        }
        pop.appendChild(inner);
        const footer = document.createElement('div');
        footer.className = 'nb-csv-cl-footer';
        const { row, saveBtn, cancelBtn } = NbWeb.formActions({
            onSave: () => onSave(checkboxes.filter(({cb}) => cb.checked).map(({row}) => row)),
            onCancel: () => onCancel?.(),
        });
        footer.appendChild(row);
        pop.appendChild(footer);
        NbWeb.formKeys(pop, saveBtn, cancelBtn);
        return pop;
    }

    // All-empty rows are never written: a row added with + and left blank, or the one the grid
    // appends when Enter (Ctrl+Enter to save) is pressed in its last row (2026-10-14).
    function _csvRowsToCsv(rows) {
        rows = rows.filter(row => row.some(cell => String(cell ?? '').trim() !== ''));
        return rows.map(row =>
            row.map(cell => {
                const s = String(cell ?? '');
                return s.includes(',') || s.includes('"') || s.includes('\n')
                    ? `"${s.replace(/"/g, '""')}"` : s;
            }).join(',')
        ).join('\n');
    }

    async function _saveCsvBlocks(triggerBtn) {
        if (!_activeSelector) return;
        const origText = triggerBtn?.textContent;
        if (triggerBtn) triggerBtn.textContent = _t('status_saving');
        try {
            const r  = await fetch('/api/note?selector=' + encodeURIComponent(_activeSelector));
            const d  = await r.json();
            let raw  = d.raw || d.body || '';

            // Only this note's own grids line up with its csv blocks: one inside a chapter pulled in
            // with {{inline:}} (or the annotation footer) used to shift the match, and the chapter's
            // rows were written into this note's block (2026-10-14, e2e csv-save.spec.js).
            const _ownGrids = sel => [...(document.getElementById('nb-preview-content') || document).querySelectorAll(sel)]
                .filter(h => !h.closest('.nb-inline-content, .nb-annotation-foot'));

            // Template csv blocks: ```csv token\n...\n``` — save only user data rows
            const tmplHosts = _ownGrids('.nb-csv-block[data-csv-token]');
            let tmplIdx = 0;
            raw = raw.replace(/```csv ([\w-]+)\n([\s\S]*?)```/g, (match, token) => {
                const host = tmplHosts[tmplIdx++];
                const ws = host?._csvSheet;
                if (!ws) return match;
                const footerCount = parseInt(host.dataset.csvFooterCount || '0', 10);
                const allData = ws.getData();
                const dataRows = footerCount > 0 ? allData.slice(0, -footerCount) : allData;
                return `\`\`\`csv ${token}\n${_csvRowsToCsv(dataRows)}\n\`\`\``;
            });

            // Plain csv blocks: ```csv\n...\n``` — save header + all rows
            const plainHosts = _ownGrids('.nb-csv-block:not([data-csv-token])');
            let plainIdx = 0;
            raw = raw.replace(/```csv\n([\s\S]*?)```/g, (match) => {
                const host = plainHosts[plainIdx++];
                const ws = host?._csvSheet;
                if (!ws) return match;
                const headers = host.dataset.csvHeaders ? JSON.parse(host.dataset.csvHeaders) : [];
                const data    = ws.getData();
                const allRows = headers.length ? [headers, ...data] : data;
                return '```csv\n' + _csvRowsToCsv(allRows) + '\n```';
            });

            const wr = await fetch('/api/note', {
                method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({selector: _activeSelector, content: raw}),
            });
            const wd = await wr.json();
            if (wd.success) {
                _bustCache(_activeSelector);
                // Sync domain journals — one call per unique token (note may have multiple blocks)
                const tokenHosts = _ownGrids('.nb-csv-block[data-csv-token]');
                const uniqueTokens = [...new Set(tokenHosts.map(h => h.dataset.csvToken))];
                await Promise.all(uniqueTokens.map(token =>
                    fetch('/api/t/journal/from-csv', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ selector: _activeSelector, token }),
                    }).catch(() => {})
                ));
                // Clear journals for any csv token removed from the note body
                const presentTokens  = new Set(tokenHosts.map(h => h.dataset.csvToken));
                const expectedTokens = [].concat(d.meta?.csv || []);
                await Promise.all(expectedTokens
                    .filter(t => !presentTokens.has(t))
                    .map(t => fetch('/api/t/journal/from-csv', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ selector: _activeSelector, token: t, clear: true }),
                    }).catch(() => {}))
                );
                _csvSetDirty(false);
                if (triggerBtn) {
                    triggerBtn.textContent = _t('status_saved');
                    setTimeout(() => { triggerBtn.textContent = origText; }, 1200);
                }
            } else {
                alert('Save failed: ' + (wd.stderr || 'unknown'));
            }
        } catch(e) {
            alert('Save error: ' + e);
        } finally {
            if (triggerBtn?.textContent === _t('status_saving')) triggerBtn.textContent = origText;
        }
    }

    let _sheetInstance  = null;
    // "First row is header" is a manual, per-open toggle (see .nb-sheet-header-label in
    // index.html) -- never auto-detected. A real file this feature was built for
    // (djp:accounting/csv/accountactivity.csv, a raw bank export) has no header row at
    // all; auto-treating row 1 as a header would silently pull a real transaction out
    // of the data grid, and _saveSheet would then write it back that way too. Defaults
    // off on every note open, not remembered across notes, for the same reason.
    let _sheetHeaderMode = false;
    let _sheetHeaderRow  = null;   // cell values of the header row while _sheetHeaderMode is true
    // Set by real edits inside the grid (cell change, row insert/delete, undo/redo) --
    // NOT by _sheetInitGrid itself, so re-rendering for the header toggle (which
    // preserves live data through a destroy+recreate) never falsely marks dirty on
    // its own. openNote()'s navigation guard checks this the same way it checks
    // _editing for the markdown editor -- see its own comment for why this exists.
    let _sheetDirty = false;

    function _sheetInitGrid(host, allRows, headerMode) {
        if (_sheetInstance) { try { jspreadsheet.destroy(host); } catch(_) {} _sheetInstance = null; }
        const headerRow = headerMode ? (allRows[0] || []) : [];
        const dataRows  = headerMode ? allRows.slice(1) : allRows;
        const columns = headerMode
            ? _csvAutoColumns(headerRow, dataRows)
            : (dataRows.length ? _csvColumnWidths(dataRows).map(width => ({ width, wordWrap: true })) : undefined);
        const markDirty = () => { _sheetDirty = true; };
        // minDimensions only for a genuinely empty new file -- gives a blank grid room to
        // type into. Applying it to real data padded every save with trailing empty
        // cells for any file narrower than 6 columns or shorter than 8 rows (the real
        // motivating file, a 5-column bank export, hit this on every single save).
        //
        // The on*() callbacks are deliberately top-level (siblings of `worksheets`),
        // not nested inside the worksheet config -- jspreadsheet-ce only dispatches
        // them from there. Confirmed empirically 2026-07-21: identical callbacks
        // placed inside worksheets[0] are silently never called (no error, they're
        // just never wired up), even though they show up fine on ws.options if you
        // go looking -- worth remembering before assuming a jspreadsheet option that
        // "looks set" is actually live.
        _sheetInstance = jspreadsheet(host, {
            worksheets: [{
                data: dataRows.length ? dataRows : [['']],
                minDimensions: dataRows.length ? undefined : [6, 8],
                columns,
            }],
            onchange:    markDirty,
            oninsertrow: markDirty,
            ondeleterow: markDirty,
            onundo:      markDirty,
            onredo:      markDirty,
        });
        _sheetHeaderRow = headerMode ? headerRow : null;
    }

    function _renderSheet(note) {
        const host = document.getElementById('nb-sheet-host');
        if (!host) { console.error('nb-sheet-host not found'); return; }

        const raw = note.raw || note.body || '';
        const rows = raw.split('\n').filter(r => r.trim() !== '').map(r =>
            r.split(',').map(cell => cell.replace(/^"|"$/g, '').replace(/""/g, '"'))
        );

        _sheetHeaderMode = false;   // always start unchecked for a freshly opened note
        _sheetDirty = false;        // fresh load -- nothing unsaved yet
        try {
            _sheetInitGrid(host, rows, false);
        } catch(e) {
            host.innerHTML = `<div style="padding:40px;color:var(--red)">Sheet init error: ${_esc(String(e))}</div>`;
            return;
        }

        // Show Save/Cancel synchronously — don't rely on async onload.
        // .nb-toolbar-only: unlike the real markdown editor, the sheet grid lives in
        // #nb-preview-content, which stays visible here -- so #nb-editor-wrap must
        // shrink to its toolbar strip instead of claiming an equal flex:1 share.
        const editorWrap = document.getElementById('nb-editor-wrap');
        editorWrap.hidden = false;
        editorWrap.classList.add('nb-toolbar-only');
        document.getElementById('nb-editor').hidden = true;
        document.getElementById('nb-save-btn').onclick = () => _saveSheet();
        document.getElementById('nb-cancel-btn').onclick = () => openNote(_activeSelector);

        const headerToggle = document.getElementById('nb-sheet-header-toggle');
        const headerLabel  = document.getElementById('nb-sheet-header-label');
        headerLabel.hidden = false;
        headerToggle.checked = false;
        headerToggle.onchange = () => {
            const host2 = document.getElementById('nb-sheet-host');
            const ws = host2?.spreadsheet?.worksheets?.[0];
            if (!ws) return;
            // Reconstruct the full row set from the *live* grid (not the original note
            // content) so in-progress edits survive the toggle.
            const allRows = _sheetHeaderMode ? [_sheetHeaderRow, ...ws.getData()] : ws.getData();
            _sheetHeaderMode = headerToggle.checked;
            _sheetInitGrid(host2, allRows, _sheetHeaderMode);
        };
    }

    async function _saveSheet() {
        if (!_activeSelector) return;
        const host = document.getElementById('nb-sheet-host');
        const spreadsheet = host?.spreadsheet;
        const ws = spreadsheet?.worksheets?.[0];
        if (!ws) { alert('Sheet not ready'); return; }
        const btn = document.getElementById('nb-save-btn');
        btn.textContent = _t('status_saving');
        try {
            const data = _sheetHeaderMode ? [_sheetHeaderRow, ...ws.getData()] : ws.getData();
            const csv = data.map(row =>
                row.map(cell => {
                    const s = String(cell ?? '');
                    return s.includes(',') || s.includes('"') || s.includes('\n')
                        ? `"${s.replace(/"/g, '""')}"` : s;
                }).join(',')
            ).join('\n');
            const r = await fetch('/api/note', {
                method: 'PUT',
                headers: {'Content-Type':'application/json'},
                body: JSON.stringify({selector: _activeSelector, content: csv}),
            });
            const d = await r.json();
            if (d.success) {
                _bustCache(_activeSelector);
                _sheetDirty = false;
                btn.textContent = _t('status_saved');
                setTimeout(() => { btn.textContent = _t('btn_save'); }, 1200);
            } else {
                alert('Save failed: ' + (d.stderr || 'unknown error'));
                btn.textContent = _t('btn_save');
            }
        } catch(e) {
            btn.textContent = _t('btn_save');
            throw e;
        }
    }

    // Resolve a wikilink selector to a full nb selector.
    // Plain titles (no ":" and not a bare integer) are matched by title
    // within the current notebook, enabling [[Shop]] to work like Quartz wikilinks.
    async function _resolveWikilinkSelector(sel) {
        if (!sel) return sel
        if (sel.includes(':') || /^\d+$/.test(sel)) return sel
        const cached = _wikilinkCache.get('\x00' + sel)
        if (cached) return cached
        try {
            // Use the notebook of the note currently displayed, not the list panel's notebook.
            // When a note from hledger: is open but the list shows docs:, bare [[links]] must
            // still resolve within hledger — NbNav.notebook would give the wrong scope.
            const activeSel = NbMain.activeSelector() || ''
            const activeNb  = activeSel.includes(':') ? activeSel.split(':')[0] : null
            const nb = activeNb || (NbNav.notebook === '_all' ? 'home' : NbNav.notebook)
            const r  = await fetch(`/api/notes?notebook=${encodeURIComponent(nb)}&q=${encodeURIComponent(sel)}`)
            const d  = await r.json()
            const lower = sel.toLowerCase()
            const match = (d.notes || []).find(n =>
                (n.title || '').toLowerCase() === lower ||
                (n.filename || '').replace(/\.[^.]+$/, '').toLowerCase() === lower
            )
            if (match) { _wikilinkCache.set('\x00' + sel, match.selector); return match.selector }
        } catch(e) { /* fall through */ }
        return sel
    }

    async function _resolveWikilinks(container) {
        const spans = [...container.querySelectorAll('.nb-wiki-link[data-autolabel]')];
        if (!spans.length) return;
        // Only count spans whose label needs a network fetch — cached hits are instant
        const uncached = spans.filter(s => {
            const raw = s.dataset.selector;
            if (!raw) return false;
            // selector is cached if either the raw key or a resolved selector key exists
            return !_wikilinkCache.has(raw) && !_wikilinkCache.has('\x00' + raw);
        });
        if (uncached.length) _StatusPill.add(uncached.length);
        await Promise.all(spans.map(async span => {
            const raw = span.dataset.selector;
            if (!raw) return;
            const needsTick = uncached.includes(span);
            try {
                // Resolve plain titles to full selectors first
                const sel = await _resolveWikilinkSelector(raw)
                let title;
                if (_wikilinkCache.has(sel)) {
                    title = _wikilinkCache.get(sel);
                } else {
                    const r = await fetch('/api/note?selector=' + encodeURIComponent(sel));
                    if (!r.ok) return;
                    const d = await r.json();
                    title = d.meta?.alias || d.title || d.filename || sel;
                    _wikilinkCache.set(sel, title);
                }
                if (title && title !== raw) span.textContent = title;
            } catch(e) { /* leave as-is */ }
            finally { if (needsTick) _StatusPill.tick(); }
        }));
    }

    // ── Cross-reference enrichment ────────────────────────────────────────────
    // Triggered by frontmatter `xref: <notebook>`. Searches heading words against
    // note titles (+ annotation free text) in the target notebook and injects
    // small [N] reference indicators after matching words.
    // Suppress specific words with `xref-ignore: [word, word]` in frontmatter.

    const _XREF_STOP = new Set([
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
    ]);

    function _stemXref(word) {
        let w = word.toLowerCase().replace(/[^a-z0-9]/g, '');
        if (w.length < 4) return w;
        const rules = [
            ['ations',''],['ation',''],['ings',''], ['ing',''],
            ['ions',''], ['ion',''], ['ments',''],['ment',''],
            ['ness',''], ['ities',''],['ity',''], ['ies','y'],
            ['ves','f'], ['ed',''],  ['ly',''],  ['er',''],
            ['es',''],   ['s',''],
        ];
        for (const [suf, rep] of rules) {
            if (w.endsWith(suf) && w.length - suf.length >= 3)
                return w.slice(0, w.length - suf.length) + rep;
        }
        return w;
    }

    function _xrefUrlLabel(url) {
        try {
            const u    = new URL(url);
            const host = u.hostname.replace(/^www\./, '');
            if (host === 'en.wikipedia.org' || host === 'wikipedia.org') {
                const slug = u.pathname.split('/').pop() || '';
                return 'Wikipedia: ' + decodeURIComponent(slug).replace(/_/g, ' ');
            }
            if (host === 'github.com') {
                const parts = u.pathname.split('/').filter(Boolean);
                return parts.length >= 2 ? `GitHub: ${parts[0]}/${parts[1]}` : 'GitHub';
            }
            if (host === 'youtube.com' || host === 'youtu.be') return 'YouTube';
            if (host === 'vimeo.com') return 'Vimeo';
            return host;
        } catch { return url; }
    }

    async function _enrichXref(container, note) {
        // xref: accepts a string, URL, or list — three resolver types:
        //   "hledger:" / "accts:tutorial/"  → notebook/folder: heading words vs note titles
        //   "Takeout:docs/ref.md"            → file: heading words vs headings in that file
        //   "https://..."                    → URL: appended as "See also" footer link
        const xrefRaw = note.effective_xref ?? note.meta?.xref;
        const targets = (Array.isArray(xrefRaw) ? xrefRaw : [xrefRaw])
            .map(t => {
                // YAML parses 'hledger:' inside a flow list as {hledger: null} — unwrap it
                if (t && typeof t === 'object' && !Array.isArray(t)) {
                    const k = Object.keys(t);
                    if (k.length === 1 && t[k[0]] == null) return `${k[0]}:`;
                }
                return String(t || '').trim();
            })
            .filter(Boolean);
        if (!targets.length) return;

        const isUrl  = t => /^https?:\/\//.test(t);
        const isFile = t => !isUrl(t) && t.endsWith('.md');

        const urlTargets = targets.filter(isUrl);
        const filTargets = targets.filter(isFile);
        const nbTargets  = targets.filter(t => !isUrl(t) && !isFile(t));

        const rendered = container.querySelector('.nb-rendered') ?? container;

        // ── URL targets: "See also" footer — links rendered immediately,
        //    Wikipedia summaries fetched in parallel and injected in place ──
        if (urlTargets.length) {
            const foot = document.createElement('div');
            foot.className = 'nb-xref-urls';
            for (const url of urlTargets) {
                const row = document.createElement('div');
                row.className = 'nb-xref-url-row';

                const a = document.createElement('a');
                a.href = url; a.target = '_blank'; a.rel = 'noopener noreferrer';
                a.textContent = _xrefUrlLabel(url);
                row.appendChild(a);

                // Wikipedia: fetch summary and inject extract below the link
                try {
                    const u = new URL(url);
                    if (u.hostname === 'en.wikipedia.org' || u.hostname === 'wikipedia.org') {
                        const slug = u.pathname.split('/').pop();
                        if (slug) {
                            const extract = document.createElement('div');
                            extract.className = 'nb-xref-url-extract';
                            row.appendChild(extract);
                            fetch(`https://en.wikipedia.org/api/rest_v1/page/summary/${encodeURIComponent(slug)}`)
                                .then(r => r.ok ? r.json() : null)
                                .then(d => { if (d?.extract) extract.textContent = d.extract; else extract.remove(); })
                                .catch(() => extract.remove());
                        }
                    }
                } catch { /* non-URL or parse error — link only */ }

                foot.appendChild(row);
            }
            rendered.appendChild(foot);
        }

        if (!filTargets.length && !nbTargets.length) return;

        const ignoreRaw = note.meta?.['xref-ignore'];
        const ignoreSet = new Set(
            (Array.isArray(ignoreRaw) ? ignoreRaw
                : String(ignoreRaw || '').split(/[\s,]+/))
                .map(w => w.toLowerCase().trim()).filter(Boolean)
        );

        // Inline includes (book chapters, {{inline:}}) load asynchronously.
        // Wait for eager inlines (nb-inlines-settled), then force any deferred ones and
        // wait for all of them (nb-inlines-complete) so every chapter's headings are in the DOM.
        if (rendered.querySelector(_INLINE_PENDING)) {
            await _whenInlinesSettled(container);
            if (rendered.querySelector(_INLINE_PENDING)) {
                // Deferred inlines remain — force them all, then wait for complete
                _StatusPill.forceAll();
                await new Promise(resolve =>
                    container.addEventListener('nb-inlines-complete', resolve, { once: true }));
            }
        }

        const headings = [...rendered.querySelectorAll('h1,h2,h3,h4,h5,h6,[data-xref-heading]')];
        if (!headings.length) return;

        // Build word → stem map from all heading text (skip stop/ignore/short words)
        const wordToStem = new Map();
        for (const h of headings) {
            for (const raw of h.textContent.match(/[a-zA-Z][a-zA-Z0-9-]*/g) ?? []) {
                const clean = raw.toLowerCase();
                if (clean.length < 3 || _XREF_STOP.has(clean) || ignoreSet.has(clean)) continue;
                const stem = _stemXref(clean);
                if (stem && stem.length >= 3) wordToStem.set(clean, stem);
            }
        }
        if (!wordToStem.size) return;

        const stems    = [...new Set(wordToStem.values())];
        const stemsEnc = encodeURIComponent(stems.join(','));

        // Parallel-fetch all targets (notebook + file), merge into one matchMap keyed by stem
        const matchMap = {};
        const _mergeRefs = (d, keyFn = r => r.selector) => {
            if (d.error) return;
            for (const [stem, refs] of Object.entries(d)) {
                if (!matchMap[stem]) matchMap[stem] = [];
                for (const ref of refs) {
                    if (!matchMap[stem].some(x => keyFn(x) === keyFn(ref)))
                        matchMap[stem].push(ref);
                }
            }
        };
        await Promise.all([
            ...nbTargets.map(async target => {
                try {
                    const r = await fetch(`/api/xref?target=${encodeURIComponent(target)}&stems=${stemsEnc}`);
                    if (r.ok) _mergeRefs(await r.json());
                } catch { /* skip failed target */ }
            }),
            ...filTargets.map(async target => {
                try {
                    const r = await fetch(`/api/xref/headings?selector=${encodeURIComponent(target)}&stems=${stemsEnc}`);
                    // file refs are deduped by selector+title since same file can match multiple headings
                    if (r.ok) _mergeRefs(await r.json(), ref => `${ref.selector}\x00${ref.title}`);
                } catch { /* skip failed target */ }
            }),
        ]);
        if (!Object.keys(matchMap).length) return;

        // Assign sequential reference numbers per unique (selector, title) pair
        const refNums = new Map();
        let refN = 0;
        const getRef = key => { if (!refNums.has(key)) refNums.set(key, ++refN); return refNums.get(key); };

        for (const h of headings) {
            const walker = document.createTreeWalker(h, NodeFilter.SHOW_TEXT);
            const textNodes = [];
            let tn;
            while ((tn = walker.nextNode())) {
                if (!tn.parentElement?.closest('code,script')) textNodes.push(tn);
            }
            for (const textNode of textNodes) {
                const text = textNode.textContent;
                const frag = document.createDocumentFragment();
                let lastIdx = 0, hasRef = false;
                for (const m of text.matchAll(/[a-zA-Z][a-zA-Z0-9-]*/g)) {
                    const stem = wordToStem.get(m[0].toLowerCase());
                    const refs = stem ? matchMap[stem] : null;
                    if (m.index > lastIdx) frag.appendChild(document.createTextNode(text.slice(lastIdx, m.index)));
                    frag.appendChild(document.createTextNode(m[0]));
                    if (refs?.length) {
                        for (const ref of refs) {
                            const key = `${ref.selector}\x00${ref.title || ''}`;
                            const sup = document.createElement('sup');
                            sup.className       = 'nb-xref-ref';
                            sup.title           = ref.title;
                            sup.textContent     = `[${getRef(key)}]`;
                            sup.dataset.xrefSel = ref.selector;
                            sup.addEventListener('click', e => { e.stopPropagation(); NbMain.openNote(ref.selector); });
                            frag.appendChild(sup);
                            hasRef = true;
                        }
                    }
                    lastIdx = m.index + m[0].length;
                }
                if (lastIdx < text.length) frag.appendChild(document.createTextNode(text.slice(lastIdx)));
                if (hasRef) textNode.replaceWith(frag);
            }
        }
    }

    // ── codeblock renderer dispatch — delegates to NbWeb plugin system ────────
    if (typeof marked !== 'undefined') {
        marked.use({ renderer: {
            code({ text, lang }) {
                const r = NbWeb.getCodeblockRenderer(lang);
                if (r?.html) return r.html(text);
                return false;
            }
        }});
    }

    // marked.parse with the global code-renderer bypassed — produces plain
    // <pre><code> for every fenced block. Use wherever live hydration must NOT
    // happen: template previews, version-diff views, help panels.
    function _parseMarkdownStatic(body) {
        const r = new marked.Renderer();
        r.code = ({ text, lang }) => {
            const esc = s => s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
            const src = (lang ? `\`\`\`${lang}\n${text}\n\`\`\`` : `\`\`\`\n${text}\n\`\`\``);
            return `<pre><code>${esc(src)}</code></pre>\n`;
        };
        return marked.parse(body, { renderer: r });
    }

    // ── codeblock infra + renderers → plugins/nbweb-codeblocks.js ────────────
    function _renderMarkdown(body, noteSelector = null) {
        if (typeof marked === 'undefined') return `<pre>${_esc(body)}</pre>`;
        // Pre-process wiki-links and hashtags before marked.
        // Split on fenced code blocks and inline code first so [[links]] and
        // #tags inside backticks are never converted.
        const _processInline = chunk =>
            chunk
                .replace(/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (_, target, label) => {
                    const hashIdx  = target.indexOf('#')
                    const page     = hashIdx >= 0 ? target.slice(0, hashIdx) : target
                    const frag     = hashIdx >= 0 ? target.slice(hashIdx + 1) : ''
                    const fragAttr = frag ? ` data-fragment="${_esc(frag)}"` : ''
                    return `<span class="nb-wiki-link" data-selector="${_esc(page)}"${fragAttr}${label ? '' : ' data-autolabel="1"'}>${_esc(label || target)}</span>`
                })
                .replace(/(^|\s)(#[\w/-]+)/g, (_, pre, tag) =>
                    `${pre}<span class="nb-tag-link">${_esc(tag)}</span>`)
                // {{inline: path}}/{{inline: card path}} alone on its own paragraph line
                // (the documented/intended usage) becomes a placeholder div *before* marked
                // ever sees it, same technique as the csv-block pre-processing below --
                // marked recognises a bare `<div ...>` line as an HTML block and passes it
                // through untouched, so the eventual block-level replacement in Stage 2
                // (_resolveInlineQueries) never ends up trapped inside a <p>. {{inline:}}
                // used genuinely mid-sentence (not alone on its own line) doesn't match here
                // and still falls through to the existing text-node/span path unchanged.
                .replace(/^[ \t]*\{\{inline:\s*([^}]+)\}\}[ \t]*$/gm, (_, arg) =>
                    `<div class="nb-inline-pending" data-query="${_esc(arg.trim())}"></div>`);
        // A raw <img ...> tag alone on its own line is a valid CommonMark "HTML
        // block", which keeps consuming every following line verbatim until the
        // next blank line -- including a ```fenced code block``` or `## heading`
        // directly below it with no blank-line separator. The image-embed feature
        // (Ctrl+Shift+1 / camera button) splices exactly this shape at the cursor
        // with no separation guarantee, so embedding an image right above a
        // timedot/csv block (or anything else) silently turns everything up to
        // the next blank line into inert literal text instead of a live widget.
        // Confirmed live 2026-09-08 on djp:projects/Seaman/nathan/nathan.md: a
        // stacked second <img> line swallowed a ```timedot block and the ##
        // heading after it. Force a blank line after any standalone <img> line
        // so marked's HTML block always terminates right there.
        body = body.replace(/^([ \t]*<img\b[^>\n]*>[ \t]*)\n(?!\n)/gm, '$1\n\n');
        // Pre-process csv template blocks (```csv token) into placeholder divs before
        // marked sees them — marked drops all but the first word of the info string.
        body = body.replace(/```csv ([\w-]+)\n([\s\S]*?)```/g, (_, token, content) =>
            `<div class="nb-csv-tmpl-pending" data-token="${token}" data-content="${encodeURIComponent(content.trimEnd())}"></div>`
        );

        const _codeParts = body.split(/(````[\s\S]*?````|```[\s\S]*?```|`[^`\n]+`)/g);
        let processed = _codeParts.map((part, i) => i % 2 === 0 ? _processInline(part) : part).join('');
        let html = marked.parse(processed);
        if (noteSelector) {
            // Rewrite relative img srcs to /api/file?selector=... so images resolve
            const ci     = noteSelector.indexOf(':');
            const nb     = ci >= 0 ? noteSelector.slice(0, ci) : '';
            const rest   = ci >= 0 ? noteSelector.slice(ci + 1) : noteSelector;
            const folder = rest.includes('/') ? rest.slice(0, rest.lastIndexOf('/') + 1) : '';
            html = html.replace(/(<img\b[^>]*?\bsrc=")([^"]+)(")/g, (_, pre, src, post) => {
                if (/^(https?:|data:|\/api\/|\/\/)/.test(src)) return _;
                let imgSel;
                if (/^[\w.-]+:/.test(src)) {
                    imgSel = src;
                } else {
                    // Normalise path: resolve any ../ so nb show gets a clean selector
                    const parts = (folder + src).split('/');
                    const resolved = [];
                    for (const p of parts) {
                        if (p === '..') resolved.pop();
                        else if (p && p !== '.') resolved.push(p);
                    }
                    imgSel = `${nb}:${resolved.join('/')}`;
                }
                return `${pre}/api/file?selector=${encodeURIComponent(imgSel)}${post}`;
            });
        }
        return html;
    }

    // Fallback frontmatter display — shown above body for any note with meta fields
    // that aren't handled by a plugin previewRenderer or specialised renderer.
    // Skips `title` and `tags` which are already shown in the toolbar.
    const _FM_SKIP    = new Set(['title', 'tags']);
    const _FM_EMPTY_KEY = 'nb-fm-show-empty';

    // extraClass: lets a caller opt this instance out of the ui_hide: fm /
    // extras-toggle suppression below (see the annotation-foot call site,
    // and styles.css's #nb-preview-content.nb-hide-fm .nb-fm-fallback rule) --
    // that mechanism exists to declutter a note's own generic FM dump, not to
    // conceal an annotation's frontmatter, which is first-class content there,
    // not a fallback.
    function _renderFmFallback(meta, extraClass) {
        if (!meta || typeof meta !== 'object') return '';
        const rows = Object.entries(meta)
            .filter(([k]) => !_FM_SKIP.has(k))
            .map(([k, v]) => {
                const empty = v === null || v === undefined || v === '';
                let display;
                if (empty) {
                    display = '<em class="nb-fm-dash">—</em>';
                } else if (typeof v === 'object') {
                    display = _esc(JSON.stringify(v));
                } else {
                    const s = String(v);
                    display = s.includes('\n')
                        ? `<pre style="margin:0;white-space:pre-wrap;font-size:0.9em">${_esc(s.trim())}</pre>`
                        : _esc(s);
                }
                return `<div class="nb-contact-row${empty ? ' nb-fm-empty-row' : ''}">` +
                    `<span class="nb-contact-label">${_esc(k)}</span>` +
                    `<span class="nb-contact-value">${display}</span>` +
                    `</div>`;
            });
        if (!rows.length) return '';
        const showEmpty = localStorage.getItem(_FM_EMPTY_KEY) === '1';
        return `<div class="nb-contact-fields nb-fm-fallback${extraClass ? ' ' + extraClass : ''}${showEmpty ? ' nb-fm-show-empty' : ''}" data-fm-fallback>` +
            rows.join('') +
            `<button class="nb-fm-empty-toggle nb-tw-btn" title="Toggle empty fields">` +
            `${showEmpty ? 'Hide empty' : 'Show empty'}</button>` +
            `</div>`;
    }

    // Recursive collapsible tree for the JSON code-view toggle. `key` is the property
    // name when called for an object member; omitted at the top level and for array items.
    function _buildJsonTree(value, key) {
        const keyHtml = key !== undefined ? `<span class="nb-json-key">${_esc(key)}</span>: ` : '';
        if (value === null || value === undefined)
            return `<div class="nb-json-line">${keyHtml}<span class="nb-json-null">null</span></div>`;
        if (Array.isArray(value)) {
            if (!value.length) return `<div class="nb-json-line">${keyHtml}<span class="nb-json-punct">[]</span></div>`;
            const items = value.map(v => _buildJsonTree(v)).join('');
            return `<details class="nb-json-node" open><summary>${keyHtml}<span class="nb-json-punct">[${value.length}]</span></summary><div class="nb-json-children">${items}</div></details>`;
        }
        if (typeof value === 'object') {
            const keys = Object.keys(value);
            if (!keys.length) return `<div class="nb-json-line">${keyHtml}<span class="nb-json-punct">{}</span></div>`;
            const items = keys.map(k => _buildJsonTree(value[k], k)).join('');
            return `<details class="nb-json-node" open><summary>${keyHtml}<span class="nb-json-punct">{${keys.length}}</span></summary><div class="nb-json-children">${items}</div></details>`;
        }
        if (typeof value === 'string')
            return `<div class="nb-json-line">${keyHtml}<span class="nb-json-string">"${_esc(value)}"</span></div>`;
        if (typeof value === 'boolean')
            return `<div class="nb-json-line">${keyHtml}<span class="nb-json-bool">${value}</span></div>`;
        return `<div class="nb-json-line">${keyHtml}<span class="nb-json-number">${value}</span></div>`;
    }

    function _renderBookmark(note) {
        const urlMatch = note.raw.match(/<(https?:\/\/[^>]+)>/);
        const url = urlMatch ? urlMatch[1] : '';
        return `
            <div style="margin-bottom:16px">
              <h1>${_esc(note.title)}</h1>
              ${url ? `<a href="${_esc(url)}" target="_blank" rel="noopener noreferrer" style="color:var(--accent);font-size:13px">${_esc(url)}</a>` : ''}
            </div>
            ${_renderMarkdown(note.body)}`;
    }

    function _renderTodo(note) {
        // Replace markdown checkboxes with real ones
        let taskNum = 0;
        const html = _renderMarkdown(note.body.replace(/- \[([ x])\] (.+)/g, (_, state, text) => {
            const n   = ++taskNum;
            const chk = state === 'x' ? 'checked' : '';
            return `<li><label><input type="checkbox" class="nb-todo-check" data-task="${n}" ${chk}> ${_esc(text)}</label></li>`;
        }));
        return html;
    }

    async function _toggleTask(selector, taskNum, done) {
        await fetch('/api/todo', {
            method: 'POST',
            headers: {'Content-Type':'application/json'},
            body: JSON.stringify({selector, done, task: Number(taskNum)}),
        });
    }

    // ── Panel menus ────────────────────────────────────────────────
    // _showDropdown/_bindListMenu/_bindSortBtn moved to ui-chrome.js (tier 4,
    // 2026-07-08). _applyNbSort/_applySort stay here -- they're thin kernel-state
    // mutators (write _nbSortMode/_sortMode, call kernel-only renderList/
    // _getSortedNotes/_updateSortBtn/NbNotebooksPage.renderNbList) that the
    // satellite reaches via NbMain.applyNbSort()/applySort() rather than owning.

    function _applyNbSort(mode) {
        _nbSortMode = mode;
        const btn = document.getElementById('nb-sort-btn');
        if (btn) btn.classList.toggle('nb-sort-active', mode !== 'active-first');
        // Call-time reference into notebooks-page.js -- deferred (inside a function
        // body, not a return-object literal), so NOT order-sensitive regardless of
        // index.html script position, unlike the bare NbX.method entries below.
        // Zero-arg: the satellite re-renders from its own privatized list state --
        // the kernel has no independent use for the notebooks array itself, only
        // for _nbSortMode (read by _bindSortBtn's dropdown-active checkmarks below).
        NbNotebooksPage.renderNbList();
    }

    function _applySort(mode) {
        _sortMode = mode;
        renderList(_getSortedNotes(_lastNotes), true);
        _updateSortBtn();
    }

    // ── Extras toggle / preview menu / multi-select ──────────────────
    // All moved to ui-chrome.js (tier 4, 2026-07-08) except clearNote, which
    // stays -- only touches _activeSelector, already Tier-A public.

    function clearNote(msg) {
        _activeSelector = null;
        document.getElementById('nb-preview-toolbar').hidden = true;
        document.getElementById('nb-preview-content').innerHTML =
            `<div id="nb-welcome"><h2>nb-web</h2><p>${msg || ''}</p></div>`;
    }

    // ── Inline editor ──────────────────────────────────────────────

    function _updateNavBtns() {
        const back = document.getElementById('nb-back-btn');
        const fwd  = document.getElementById('nb-forward-btn');
        if (back) back.hidden = _history.length === 0;
        if (fwd)  fwd.hidden  = _future.length === 0;
    }

    // Nav history persists to sessionStorage (survives reload, cleared when the
    // tab closes) so the History page and back/forward stack aren't wiped by an
    // accidental refresh -- matches how browser session history itself behaves.
    function _persistNavHistory() {
        try {
            sessionStorage.setItem(_HISTORY_STORE_KEY, JSON.stringify({ history: _history, future: _future }));
        } catch (e) { /* storage unavailable/full -- history just stays in-memory */ }
    }

    function _loadNavHistory() {
        try {
            const raw = sessionStorage.getItem(_HISTORY_STORE_KEY);
            if (!raw) return;
            const d = JSON.parse(raw);
            if (Array.isArray(d.history)) _history.push(...d.history);
            if (Array.isArray(d.future))  _future.push(...d.future);
        } catch (e) { /* corrupt/old-format entry -- ignore and start fresh */ }
    }

    function _pushCapped(stack, entry) {
        stack.push(entry);
        if (stack.length > _HISTORY_MAX) stack.shift();
    }

    function _currentHistoryEntry() {
        if (_activeSelector) return { sel: _activeSelector, scrollTop: document.getElementById('nb-preview-content')?.scrollTop || 0 };
        if (NbNav.activeCmd) return { cmd: NbNav.activeCmd };
        return null;
    }

    function _restoreEntry(entry) {
        if (!entry) return;
        if (entry.cmd) { NbNav.activateCmd(entry.cmd); return; }
        const sel = typeof entry === 'object' ? entry.sel : entry;
        const top = typeof entry === 'object' ? entry.scrollTop : 0;
        openNote(sel, false, top ? { restoreScrollTop: top } : {});
    }

    function _goBack() {
        if (!_history.length) return;
        const cur = _currentHistoryEntry();
        if (cur) _pushCapped(_future, cur);
        _restoreEntry(_history.pop());
        _persistNavHistory();
    }

    function _goForward() {
        if (!_future.length) return;
        const cur = _currentHistoryEntry();
        if (cur) _pushCapped(_history, cur);
        _restoreEntry(_future.pop());
        _persistNavHistory();
    }

    function _bindPreviewActions() {
        document.getElementById('nb-back-btn').addEventListener('click', _goBack);
        document.getElementById('nb-forward-btn').addEventListener('click', _goForward);
        document.getElementById('nb-done-btn').addEventListener('click', _markTodoDone);
        document.getElementById('nb-refresh-btn').addEventListener('click', () => {
            if (_activeSelector) openNote(_activeSelector, false);
        });
        document.getElementById('nb-edit-btn').addEventListener('click', () => _openEditor());
        // nb-save-btn onclick is set contextually: _saveNote in _openEditor, _saveSheet in sheet onload
        document.getElementById('nb-cancel-btn').addEventListener('click', _closeEditor);
        document.getElementById('nb-delete-btn').addEventListener('click', _deleteNote);
        document.getElementById('nb-pin-indicator')?.addEventListener('click', NbUiChrome.togglePin);

        // Click title to copy the notebook:folder(s)/filename selector to clipboard —
        // must be the path-qualified form, not an id shorthand: ids are assigned
        // per-folder (see read_index in app.py), so "notebook:id" is not unique
        // across folders and can silently resolve to the wrong note.
        const titleEl = document.getElementById('nb-preview-title');
        if (titleEl) {
            titleEl.style.cursor = 'pointer';
            titleEl.title = _t('tip_copy_selector');
            titleEl.addEventListener('click', () => {
                const link = _activeSelector;
                if (!link) return;
                navigator.clipboard.writeText(link).then(() => {
                    const orig = titleEl.textContent;
                    titleEl.textContent = `✓ ${link}`;
                    setTimeout(() => { titleEl.textContent = orig; }, 1500);
                });
            });
        }

        // Markdown reference modal
        const _mkdModal = document.getElementById('nb-mkd-modal');
        function _toggleMkdModal() { _mkdModal.hidden = !_mkdModal.hidden; }
        document.getElementById('nb-mkd-ref-btn').addEventListener('click', _toggleMkdModal);
        document.getElementById('nb-editor-help-btn')?.addEventListener('click', e => showPageHelp(e.currentTarget, 'editor', { withNote: true }));
        document.getElementById('nb-mkd-modal-close').addEventListener('click', () => { _mkdModal.hidden = true; });
        document.querySelectorAll('.nb-mkd-ref-trigger').forEach(b => b.addEventListener('click', _toggleMkdModal));
        _mkdModal.addEventListener('click', e => { if (e.target === _mkdModal) _mkdModal.hidden = true; });
        document.addEventListener('keydown', e => { if (e.key === 'Escape' && !_mkdModal.hidden) _mkdModal.hidden = true; });

        // Image embed: camera-icon button + Ctrl+Shift+1, Edit mode only.
        // Core feature (not plugin-scoped), so it's wired directly here rather
        // than through NbWeb.getEditorKeybindings, which only sources plugin
        // editorKeybindings entries -- see nb-web CLAUDE.md's image-embed notes.
        document.getElementById('nb-img-embed-btn').addEventListener('click', () => {
            const ta = document.getElementById('nb-editor');
            _openImageEmbedModal(ta, ta._editingNote);
        });
        document.getElementById('nb-editor').addEventListener('keydown', e => {
            // e.code (physical key), not e.key, so this fires from Ctrl+Shift+1
            // regardless of keyboard layout -- Shift+1 only produces the "!"
            // character on a US layout.
            if (e.ctrlKey && e.shiftKey && e.code === 'Digit1') {
                e.preventDefault();
                _openImageEmbedModal(e.target, e.target._editingNote);
            }
        });

        // Line number toggle
        const _lnBtn    = document.getElementById('nb-ln-btn');
        const _lnGutter = document.getElementById('nb-ln-gutter');
        const _ta       = document.getElementById('nb-editor');
        let _lnActive   = false;

        function _syncLineNumbers() {
            const count = _ta.value.split('\n').length;
            _lnGutter.textContent = Array.from({length: count}, (_, i) => i + 1).join('\n');
            _lnGutter.scrollTop = _ta.scrollTop;
        }
        _ta.addEventListener('input',  () => { if (_lnActive) _syncLineNumbers(); });
        _ta.addEventListener('scroll', () => { if (_lnActive) _lnGutter.scrollTop = _ta.scrollTop; });

        _lnBtn.addEventListener('click', () => {
            _lnActive = !_lnActive;
            _lnGutter.hidden = !_lnActive;
            _lnBtn.classList.toggle('nb-active', _lnActive);
            if (_lnActive) _syncLineNumbers();
        });
    }

    // Single source of truth for preview-pane button visibility.
    // Prevents the double-row situation where preview-actions and editor-toolbar
    // are simultaneously visible, or the done-bar stacks on top of them.
    function _setPaneMode(mode) {
        document.getElementById('nb-done-bar')?.remove();
        document.getElementById('nb-tmpl-save-bar')?.remove();
        // Always close annotation editor when switching modes or loading a new note
        const annWrap = document.getElementById('nb-ann-editor-wrap');
        if (!annWrap.hidden) {
            annWrap.hidden = true;
            document.getElementById('nb-preview-pane').classList.remove('nb-ann-editing');
            document.getElementById('nb-preview-content').style.flexBasis = '';
            document.getElementById('nb-ann-save-btn').textContent = 'Save';
        }
        const previewActions = document.getElementById('nb-preview-actions');
        const editorWrap     = document.getElementById('nb-editor-wrap');
        const previewContent = document.getElementById('nb-preview-content');
        if (mode === 'edit') {
            previewActions.hidden = true;
            editorWrap.hidden     = false;
            previewContent.hidden = true;
            document.getElementById('nb-fm-blocks').hidden = true;
            document.getElementById('nb-tabs-bar').hidden  = true;
        } else {
            previewActions.hidden = false;
            editorWrap.hidden     = true;
            previewContent.hidden = false;
            if (_activeNote) { _buildFmBlocks(_activeNote); _buildTabs(_activeNote); }
        }
    }

    function _populateEditor(sel, raw, saveFn, note = null) {
        _undoBuffer[sel] = raw;
        const ta = document.getElementById('nb-editor');
        ta.value = raw;
        ta._editingNote = note;
        document.getElementById('nb-save-btn').onclick = saveFn;

        // Install plugin keybindings for this note; remove any previous handler
        if (ta._pluginKeyHandler) ta.removeEventListener('keydown', ta._pluginKeyHandler);
        ta._pluginKeyHandler = null;
        const _bindings = NbWeb.getEditorKeybindings(note);
        if (_bindings.length) {
            ta._pluginKeyHandler = e => {
                for (const b of _bindings) {
                    if (e.key === b.key &&
                        !!b.ctrl  === e.ctrlKey &&
                        !!b.shift === e.shiftKey &&
                        !!b.alt   === e.altKey) {
                        e.preventDefault();
                        b.action(ta, note);
                        return;
                    }
                }
            };
            ta.addEventListener('keydown', ta._pluginKeyHandler);
        }

        ta.focus();
    }

    // ── Image embed modal (camera button / Ctrl+Shift+1) ─────────────────

    // Same size vocabulary and pixel values as the gallery codeblock's own
    // _GALLERY_SIZES (plugins/nbweb-codeblocks.js) -- kept as a separate
    // constant here rather than shared, since the two files are independent
    // IIFEs, but deliberately matching values so "small"/"med"/etc. mean the
    // same thing whether an image reached the note via a gallery block or a
    // single embedded link. `full` (no width attribute) keeps the existing
    // bare-markdown `![caption](selector)` output unchanged.
    const _IMG_EMBED_SIZES = { full: null, large: 320, med: 220, small: 140, thumb: 80 };

    function _openImageEmbedModal(ta, note) {
        if (!note || !note.selector) return;
        const savedPos = ta.selectionStart;
        const overlay = document.createElement('div');
        overlay.className = 'nb-img-embed-overlay';
        overlay.innerHTML = `
            <div class="nb-img-embed-card">
                <h4>Embed Image</h4>
                <div class="nb-img-embed-sources">
                    <button type="button" class="nb-tool-btn nb-img-embed-src" data-src="camera" disabled title="Coming soon">📷 Camera</button>
                    <button type="button" class="nb-tool-btn nb-img-embed-src" data-src="images">🖼 Images</button>
                    <button type="button" class="nb-tool-btn nb-img-embed-src" data-src="browse">📂 Browse…</button>
                </div>
                <div class="nb-img-embed-body"></div>
                <div class="nb-img-embed-btns">
                    <button type="button" class="nb-tool-btn nb-img-embed-cancel">Cancel</button>
                </div>
            </div>`;
        document.body.appendChild(overlay);

        // Move focus into the modal immediately, same as nbweb-cine.js's
        // _showInsertShotOverlay. Without this, the editor textarea (outside
        // the overlay's DOM subtree entirely) keeps focus, so an Escape
        // pressed before clicking any source button never reaches this
        // overlay's own keydown listener at all -- it bubbles through the
        // textarea's own ancestry straight to ui-chrome.js's document-level
        // handler instead, which closes the whole editor.
        overlay.querySelector('.nb-img-embed-src:not(:disabled)').focus();

        const body = overlay.querySelector('.nb-img-embed-body');
        const cancel = () => {
            overlay.remove();
            ta.focus();
            ta.setSelectionRange(savedPos, savedPos);
        };
        overlay.querySelector('.nb-img-embed-cancel').addEventListener('click', cancel);
        overlay.addEventListener('click', e => { if (e.target === overlay) cancel(); });
        overlay.addEventListener('keydown', e => {
            if (e.key === 'Escape') {
                // stopPropagation matters here: cancel() refocuses the editor
                // textarea synchronously, and if this Escape keeps bubbling to
                // ui-chrome.js's document-level "Escape from inputs" handler
                // afterward, it sees a focused <textarea> and clicks the real
                // Cancel button, closing the whole editor out from under this
                // modal instead of just this modal.
                e.stopPropagation();
                cancel();
            }
        });

        // Splice the image markup at the saved cursor position -- same
        // pattern as nbweb-cine.js's _insertShotAction. "Full size" keeps the
        // plain `![name](selector)` markdown form; any other size emits a raw
        // <img width="..."> tag instead -- bare markdown has no sizing syntax,
        // but marked.js here has no sanitizer configured, so raw inline HTML
        // already passes straight through, and _renderMarkdown's img-src
        // rewrite (main.js) runs as a regex pass over the rendered HTML
        // string, matching any <img src="..."> regardless of whether it came
        // from markdown syntax or was typed as raw HTML -- so this needs no
        // rendering-pipeline changes to resolve correctly. `name` (the real
        // or Browse-renamed filename stem) doubles as alt text -- no separate
        // caption field, matching the gallery block's own convention of
        // labeling images by filename rather than tracking caption metadata.
        const finish = (imgSelector, name) => {
            _promptImageSize(body, sizeKey => {
                const px  = _IMG_EMBED_SIZES[sizeKey];
                const ins = px
                    ? `<img src="${imgSelector}" alt="${_esc(name)}" width="${px}">`
                    : `![${name}](${imgSelector})`;
                ta.value = ta.value.slice(0, savedPos) + ins + ta.value.slice(savedPos);
                const newPos = savedPos + ins.length;
                overlay.remove();
                ta.focus();
                ta.setSelectionRange(newPos, newPos);
            });
        };

        overlay.querySelectorAll('.nb-img-embed-src').forEach(btn => {
            btn.addEventListener('click', () => {
                const src = btn.dataset.src;
                if (src === 'images') _renderImagePicker(body, note, finish);
                else if (src === 'browse') _renderImageBrowse(body, note, finish);
                // 'camera' is a disabled stub -- no handler needed.
            });
        });
    }

    async function _renderImagePicker(body, note, finish) {
        body.innerHTML = '<div class="nb-img-embed-loading">Loading…</div>';
        try {
            const r = await fetch(`/api/gallery?selector=${encodeURIComponent(note.selector)}`);
            const d = await r.json();
            const images = d.images || [];
            if (!images.length) {
                body.innerHTML = '<div class="nb-gallery-empty">No existing images found here — try Browse instead.</div>';
                return;
            }
            body.innerHTML = `<div class="nb-gallery-grid nb-img-embed-grid">` +
                images.map(img => `
                    <div class="nb-gallery-cell nb-img-embed-pick" data-selector="${_esc(img.selector)}" data-name="${_esc(img.name)}">
                        <img class="nb-gallery-img" src="${_esc(img.url)}" alt="${_esc(img.name)}">
                        <div class="nb-gallery-cap">${_esc(img.name)}</div>
                    </div>`).join('') +
                `</div>`;
            body.querySelectorAll('.nb-img-embed-pick').forEach(cell => {
                cell.addEventListener('click', () => finish(cell.dataset.selector, cell.dataset.name));
            });
        } catch (e) {
            body.innerHTML = `<div class="nb-gallery-empty">Failed to load images: ${_esc(String(e))}</div>`;
        }
    }

    function _renderImageBrowse(body, note, finish) {
        const input = document.createElement('input');
        input.type = 'file';
        input.accept = 'image/*';
        input.style.display = 'none';
        document.body.appendChild(input);
        input.addEventListener('change', () => {
            const file = input.files[0];
            input.remove();
            if (!file) return;
            // Offer a rename before uploading -- this is a brand-new file
            // nothing else references yet, so unlike an already-existing
            // image (picked via the Images source, no rename step at all)
            // there's no risk of orphaning another note's link. Camera-roll
            // filenames (IMG_20260904_143201.jpg) are exactly the case this
            // is for.
            const stem = file.name.replace(/\.[^./]+$/, '');
            _promptImageFilename(body, stem, async desiredName => {
                body.innerHTML = '<div class="nb-img-embed-loading">Uploading…</div>';
                const fd = new FormData();
                fd.append('selector', note.selector);
                fd.append('file', file);
                if (desiredName) fd.append('filename', desiredName);
                try {
                    const r = await fetch('/api/note/image-embed', { method: 'POST', body: fd });
                    const d = await r.json();
                    if (!r.ok || d.error) {
                        body.innerHTML = `<div class="nb-gallery-empty">${_esc(d.error || 'upload failed')}</div>`;
                        return;
                    }
                    finish(d.selector, d.name);
                } catch (e) {
                    body.innerHTML = `<div class="nb-gallery-empty">Upload failed: ${_esc(String(e))}</div>`;
                }
            });
        });
        input.click();
    }

    function _promptImageFilename(body, defaultStem, onConfirm) {
        body.innerHTML = `
            <label>Filename <span style="font-weight:normal;opacity:.6">(rename before saving; extension kept as-is)</span></label>
            <input id="nb-img-embed-filename" type="text" value="${_esc(defaultStem || '')}" autocomplete="off">
            <div class="nb-img-embed-btns">
                <button type="button" id="nb-img-embed-upload" class="nb-tool-btn nb-btn-primary">Upload</button>
            </div>`;
        const input = body.querySelector('#nb-img-embed-filename');
        input.focus();
        input.select();
        const confirm = () => onConfirm(input.value.trim());
        body.querySelector('#nb-img-embed-upload').addEventListener('click', confirm);
        input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); confirm(); } });
    }

    function _promptImageSize(body, onConfirm) {
        body.innerHTML = `
            <label>Size</label>
            <select id="nb-img-embed-size">
                <option value="full">Full size</option>
                <option value="large">Large (320px)</option>
                <option value="med">Medium (220px)</option>
                <option value="small">Small (140px)</option>
                <option value="thumb">Thumbnail (80px)</option>
            </select>
            <div class="nb-img-embed-btns">
                <button type="button" id="nb-img-embed-insert" class="nb-tool-btn nb-btn-primary">Insert</button>
            </div>`;
        const sizeSel = body.querySelector('#nb-img-embed-size');
        sizeSel.focus();
        const confirm = () => onConfirm(sizeSel.value);
        body.querySelector('#nb-img-embed-insert').addEventListener('click', confirm);
        sizeSel.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); confirm(); } });
    }

    function _foldableImpliesDates(foldable) {
        return _foldPatterns(foldable).some(re => re.test('## 2026-01-01'));
    }

    // Today as YYYY-MM-DD in the browser's own time zone. toISOString() is UTC, which put
    // tomorrow's heading on evening edits west of Greenwich (2026-10-07, foldable.spec.js).
    function _localDate(d = new Date()) { return NbWeb.isoDate(d); }

    // > TODAY: is the hard pivot between past/actual and future/planning
    // content (see project-today-boundary.sh, .checks/) -- any automated
    // insertion of a heading or marker must land immediately before it, never
    // blindly appended at end-of-file where it could land after TODAY or
    // after future/MILESTONE content. Falls back to before the first
    // MILESTONE (no TODAY yet) or plain end-of-file (neither exists).
    // Shared by _ensureTodayHeading below and nbweb-specialty.js's
    // _appendTodayAndEdit (via NbMain.insertBeforeToday) -- one correct
    // implementation, not two.
    function _insertBeforeToday(body, content) {
        const todayM     = /^> TODAY:/m.exec(body);
        const milestoneM = /^> MILESTONE:/m.exec(body);
        if (todayM) {
            return body.slice(0, todayM.index).trimEnd() + `\n\n${content}\n\n` + body.slice(todayM.index);
        }
        if (milestoneM) {
            return body.slice(0, milestoneM.index).trimEnd() + `\n\n${content}\n\n` + body.slice(milestoneM.index);
        }
        return body.trimEnd() + `\n\n${content}\n\n`;
    }

    async function _ensureTodayHeading(sel, d) {
        const today = _localDate();
        const body  = d.raw || d.body || '';
        if (body.includes(`## ${today}`)) return;
        const updated = _insertBeforeToday(body, `## ${today}`);
        const r  = await fetch('/api/note', {
            method: 'PUT', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ selector: sel, content: updated }),
        });
        const wd = await r.json();
        if (wd.success) { d.raw = updated; d.body = updated; _bustCache(sel); }
    }

    function _openEditor(targetSelector) {
        const sel = targetSelector || _activeSelector;
        if (!sel) return;
        _activeSelector = sel;

        if (_activeType === 'encrypted') {
            if (!_encPassword) {
                _encPendingEdit = true;
                openNote(sel, false);   // re-opens lock prompt; after unlock editor auto-opens
                return;
            }
            _editing = true;
            _startEditSession(sel);
            _setPaneMode('edit');
            fetch('/api/note/decrypt', {
                method: 'POST',
                headers: {'Content-Type':'application/json'},
                body: JSON.stringify({selector: sel, password: _encPassword})
            })
            .then(r => { if (r.status === 401) throw Object.assign(new Error('Wrong password'), {status: 401}); return r.json(); })
            .then(d => _populateEditor(sel, d.content, _saveEncryptedNote))
            .catch(err => {
                _closeEditor();
                if (err.status === 401) { _encPassword = null; _encPendingEdit = true; openNote(sel, false); }
                else alert('Decrypt error: ' + err.message);
            });
            return;
        }

        _editing = true;
        _startEditSession(sel);
        _setPaneMode('edit');
        const _saveBtn = document.getElementById('nb-save-btn');
        if (_saveBtn) _saveBtn.disabled = true;
        fetch('/api/note?selector=' + encodeURIComponent(sel))
            .then(r => r.json())
            .then(async d => {
                if (_saveBtn) _saveBtn.disabled = false;
                const fold = d.meta?.foldable ?? d.effective_fm?.foldable;
                if (d.meta?.date_headers || _foldableImpliesDates(fold)) await _ensureTodayHeading(sel, d);
                _editBase = typeof d.raw === 'string' ? d.raw : null;   // what the save compares against
                _populateEditor(sel, d.raw || d.body || '', _saveNote, d);
            })
            .catch(() => { if (_saveBtn) _saveBtn.disabled = false; });
    }

    async function _saveEncryptedNote() {
        if (!_activeSelector || !_encPassword) return;
        const content = document.getElementById('nb-editor').value;
        const btn = document.getElementById('nb-save-btn');
        btn.textContent = _t('status_saving');
        try {
            const r = await fetch('/api/note/encrypted', {
                method: 'PUT',
                headers: {'Content-Type':'application/json'},
                body: JSON.stringify({selector: _activeSelector, content, password: _encPassword})
            });
            const d = await r.json();
            if (d.success) {
                _bustCache(_activeSelector);
                const savedSel = _activeSelector;
                _closeEditor();
                _noAutoSelect = true;
                NbNav.reexecute();
                NbNav.pollSyncStatus();
                openNote(savedSel).finally(() => { _noAutoSelect = false; });
            } else {
                alert('Save failed: ' + (d.error || 'unknown error'));
            }
        } finally {
            btn.textContent = _t('btn_save');
        }
    }

    // A save sends the text the editor started from (_editBase): the server merges a change made
    // meanwhile in the part you didn't touch (a hook's tw_status beside your body edit), and
    // answers 409 when both changed the same part (M7, 2026-11-04). Then you choose.
    let _editBase = null;
    async function _saveNote(force = false) {
        if (!_activeSelector) return;
        const content = document.getElementById('nb-editor').value;
        const btn = document.getElementById('nb-save-btn');
        btn.textContent = _t('status_saving');
        try {
            const r = await fetch('/api/note', {
                method: 'PUT',
                headers: {'Content-Type':'application/json'},
                body: JSON.stringify({selector: _activeSelector, content,
                                      ...(_editBase !== null && force !== true ? { base: _editBase } : {})}),
            });
            const d = await r.json();
            if (r.status === 409 && d.conflict) {
                btn.textContent = _t('btn_save');
                const v = await NbWeb.choose({
                    title: 'This note changed while you were editing',
                    body: ['Something else saved it meanwhile (a task hook, another device, a sync), '
                           + 'in the same part you changed.'],
                    choices: [
                        { value: 'keep', label: 'Keep editing', primary: true,
                          hint: 'your text stays here; nothing is saved yet' },
                        { value: 'mine', label: 'Save mine anyway', danger: true,
                          hint: 'replaces their change' },
                        { value: 'theirs', label: 'Load the new version', hint: 'your edits are dropped' },
                    ],
                });
                if (v === 'mine') return _saveNote(true);
                if (v === 'theirs') {
                    const sel = _activeSelector;
                    _closeEditor();
                    _bustCache(sel);
                    openNote(sel, false);
                }
                return;
            }
            if (d.success) {
                // a tw: this save added was linked to its task (nb tw link); say if that failed
                if (d.tw_link?.errors?.length) alert(`Saved. Linking the task failed: ${d.tw_link.errors.join('; ')}`);
                _bustCache(_activeSelector);
                const savedSel = _activeSelector;
                delete _toolbarCache[NbNav.notebook];  // bust so toolbar: changes show immediately
                // Config dotfiles (.{name}.md) affect notebook config — bust so changes take effect immediately.
                const _savedFile = _activeSelector.split(':').pop().split('/').pop();
                if (_savedFile.startsWith('.')) NbWeb.bustNotebookConfigCache(NbNav.notebook);
                _closeEditor();
                _noAutoSelect = true;
                NbNav.reexecute();
                NbNav.pollSyncStatus();
                openNote(savedSel).finally(() => { _noAutoSelect = false; });
            }
            else alert('Save failed: ' + (d.stderr || 'unknown error'));
        } finally {
            btn.textContent = _t('btn_save');
        }
    }

    function _closeEditor() {
        _stopEditSession(_activeSelector);
        _editing = false;
        _editBase = null;
        _setPaneMode('preview');
        document.getElementById('nb-editor').value = '';  // never let stale content survive into next edit session
    }

    function _applyFmt(fmt, ta) {
        ta = ta || document.getElementById('nb-editor');
        const s   = ta.selectionStart, e = ta.selectionEnd;
        const sel = ta.value.slice(s, e);
        const map = {
            bold:    `**${sel || 'bold text'}**`,
            italic:  `_${sel || 'italic text'}_`,
            heading: `\n## ${sel || 'Heading'}\n`,
            link:    `[${sel || 'link text'}](url)`,
            tag:     `#${sel || 'tag'}`,
        };
        const ins = map[fmt] || sel;
        ta.setRangeText(ins, s, e, 'end');
        ta.focus();
    }

    // A task note (type: task) is half of a pair: deleting it alone left its task linked to
    // nothing (djp 2026-11-04). Ask what becomes of the task. Returns false to stop the delete.
    async function _deleteTaskNoteFirst(sel) {
        let all = null;
        try {
            const d = await (await fetch('/api/tw/note-tasks?selector=' + encodeURIComponent(sel))).json();
            // No task here (M7 a): the task can't be asked about or touched, which isn't the
            // same as "not on this machine"; it keeps its link, the dashboard lists it. The same
            // when task is here but fails (2027-01-02)
            if (d.error) {
                return confirm(`Delete "${sel}"?\n\n${d.error.replace(/[.\s]+$/, '')}: its task isn't touched and keeps ` +
                               `its link to this note (the tasknotes dashboard lists it, with a ` +
                               `way to restore or unlink, where Taskwarrior is).`);
            }
            all = d.tasks || [];
        } catch {}
        const tasks = (all || []).filter(t => t.status === 'pending' || t.status === 'waiting' || t.status === 'recurring');
        if (!tasks.length) {
            // Closed or gone: the task is left alone (editing a closed one is history noise), but
            // say what still points here (djp 2026-11-04)
            const st = all && all.length ? all[0].status : null;
            const why = st === 'completed'
                ? '\n\nIts task is completed. The journal entry made when it was done may link here.'
                : st === 'deleted' ? '\n\nIts task is deleted: only that task still links here.'
                : all ? "\n\nIts task isn't on this machine (purged, or not synced yet)." : '';
            return confirm(`Delete "${sel}"?${why}`);
        }
        const t = tasks[0];
        const name = `task ${t.id || t.uuid.slice(0, 8)} "${t.description}"`;
        const act = action => fetch('/api/tw/note-action', { method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ selector: sel, uuid: t.uuid, action }) })
            .then(r => r.json()).catch(e => ({ error: e.message }));
        const v = await NbWeb.choose({
            title: `Delete "${sel}"?`,
            body: [`This note belongs to ${name}, still ${t.status}.` +
                   (tasks.length > 1 ? ` (It serves ${tasks.length} open tasks; this asks about the first.)` : '')],
            choices: [
                { value: 'unlink', label: 'Delete the note, keep the task', primary: true,
                  hint: 'the task loses its link to this note' },
                { value: 'delete', label: 'Delete the note and the task', danger: true },
                { value: 'plain', label: 'Keep it as a plain note',
                  hint: 'nothing deleted: type: note, frontmatter kept, the task unlinked' },
            ],
        });
        if (!v) return false;
        const r = await act(v === 'plain' ? 'unlink' : v);
        if (r.error) {
            // Taskwarrior missing (the container) or the plugin failed: say so, let them choose
            return confirm(`Couldn't ${v === 'delete' ? 'delete' : 'unlink'} the task: ${r.error}\n\n` +
                           `Delete the note anyway? The task keeps its link to it ` +
                           `(the tasknotes dashboard lists it, with a way to restore or unlink).`);
        }
        if (v === 'plain') {
            _bustCache(sel);
            openNote(sel, false);
            return false;
        }
        return true;
    }

    // opts.confirmed: the caller already asked (the task header's orphan prompt). As a click
    // listener this gets the event, which has no `confirmed`.
    async function _deleteNote(opts) {
        if (!_activeSelector) return;
        const isTask = String((_activeNote || {}).type || '').toLowerCase() === 'task';
        if (opts?.confirmed !== true &&
            (isTask ? !(await _deleteTaskNoteFirst(_activeSelector)) : !confirm(`Delete "${_activeSelector}"?`))) return;
        const r = await fetch('/api/note?selector=' + encodeURIComponent(_activeSelector), {method:'DELETE'});
        const d = await r.json();
        if (d.success) {
            const deleted = _activeSelector;
            _activeSelector = null;
            // Remove synchronously from DOM and cache — don't wait for server round-trip
            document.querySelectorAll('#nb-list .nb-list-item').forEach(el => {
                if (el.dataset.selector === deleted) el.remove();
            });
            _lastNotes = (_lastNotes || []).filter(n => n.selector !== deleted);
            _pendingDeletes.add(deleted);
            document.getElementById('nb-preview-toolbar').hidden = true;
            document.getElementById('nb-preview-content').innerHTML =
                '<div id="nb-welcome"><h2>nb-web</h2><p>Note deleted.</p></div>';
            NbNav.reexecute();
            NbNav.pollSyncStatus();
        }
    }

    // ── Pre-close rules ────────────────────────────────────────────
    // Each rule: { tags: string[], action: async (note, doClose) => void }
    // action receives the fetched note and a doClose(nugget) callback.
    // Rules whose tags intersect the note's tags are run; unmatched todos
    // close immediately with no UI.

    const _PRE_CLOSE_RULES = [
        {
            tags: ['bug', 'rfe'],
            action: _commitPickerAction,
        },
        // Future rules:
        // { tags: ['timer'],  action: _timeElapsedAction },
        // { tags: ['remind'], action: _followUpAction },
    ];

    async function _markTodoDone() {
        if (!_activeSelector) return;
        document.getElementById('nb-done-bar')?.remove();

        // Fetch note once — used for tag check, passed to action (avoids re-fetch)
        const nr = await fetch('/api/note?selector=' + encodeURIComponent(_activeSelector));
        const note = await nr.json();
        const noteTags = (note.tags || []).map(t => t.toLowerCase().replace(/^#/, ''));

        const matched = _PRE_CLOSE_RULES.filter(rule =>
            rule.tags.some(tag => noteTags.includes(tag))
        );

        if (!matched.length) {
            await _doCloseTodo('', note);
            return;
        }

        // Run first matching rule (extensible to sequential chain later)
        await matched[0].action(note, _doCloseTodo);
    }

    async function _doCloseTodo(nugget, note) {
        if (nugget) {
            const newContent = (note.raw || note.body || '').trimEnd()
                + `\n\n> fixed: ${nugget}\n`;
            await fetch('/api/note', {
                method: 'PUT',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({ selector: _activeSelector, content: newContent }),
            });
        }
        const r = await fetch('/api/todo', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({ selector: _activeSelector, done: true }),
        });
        const d = await r.json();
        if (d.success) {
            document.getElementById('nb-done-bar')?.remove();
            NbNav.reexecute();
            openNote(_activeSelector);
        } else {
            alert('Failed: ' + (d.stderr || 'unknown'));
        }
    }

    async function _commitPickerAction(note, doClose) {
        const toolbar = document.getElementById('nb-preview-toolbar');
        const bar = document.createElement('div');
        bar.id = 'nb-done-bar';
        bar.className = 'nb-move-bar';

        const lbl = document.createElement('span');
        lbl.className = 'nb-move-label';
        lbl.textContent = _t('label_fixed_in');

        const sel = document.createElement('select');
        sel.className = 'nb-scope-select';
        sel.style.colorScheme = 'dark';
        sel.style.flex = '1';
        sel.style.maxWidth = '420px';

        const noneOpt = document.createElement('option');
        noneOpt.value = ''; noneOpt.textContent = '(no commit)';
        sel.appendChild(noneOpt);

        fetch('/api/git/log?n=8').then(r => r.json()).then(d => {
            (d.commits || []).forEach((c, i) => {
                const opt = document.createElement('option');
                const subj = c.subject.length > 72 ? c.subject.slice(0, 69) + '…' : c.subject;
                opt.value       = `\`${c.hash}\` ${c.subject}`;
                opt.textContent = `${c.hash}  ${subj}`;
                sel.appendChild(opt);
                if (i === 0) opt.selected = true;
            });
        });

        const doneBtn = document.createElement('button');
        doneBtn.className   = 'nb-tool-btn nb-btn-primary';
        doneBtn.textContent = _t('btn_done');

        const editBtn = document.createElement('button');
        editBtn.className   = 'nb-tool-btn';
        editBtn.textContent = _t('btn_edit');

        const skipBtn = document.createElement('button');
        skipBtn.className   = 'nb-tool-btn';
        skipBtn.textContent = _t('btn_skip');

        bar.append(lbl, sel, doneBtn, editBtn, skipBtn);
        document.getElementById('nb-preview-actions').hidden = true;
        toolbar.parentNode.insertBefore(bar, toolbar.nextSibling);
        sel.focus();

        const run = async (nugget) => {
            doneBtn.disabled = editBtn.disabled = skipBtn.disabled = true;
            doneBtn.textContent = _t('btn_marking');
            try { await doClose(nugget, note); }
            finally { doneBtn.textContent = _t('btn_done'); doneBtn.disabled = editBtn.disabled = skipBtn.disabled = false; }
        };

        doneBtn.addEventListener('click', () => run(sel.value));
        editBtn.addEventListener('click', () => { bar.remove(); _openEditor(); });
        skipBtn.addEventListener('click', () => run(''));
        bar.addEventListener('keydown', e => {
            if (e.key === 'Enter')  run(sel.value);
            if (e.key === 'Escape') {
                bar.remove();
                document.getElementById('nb-preview-actions').hidden = false;
            }
        });
    }

    // ── Cal results ────────────────────────────────────────────────

    async function runCal({ start, end, notebook }) {
        const seq    = ++_listSeq;
        const params = new URLSearchParams();
        if (notebook && notebook !== '_all') params.set('notebook', notebook);
        if (start) params.set('start', start);
        if (end)   params.set('end',   end);

        // Pass the primary query to the server — cal plugin greps note content
        // within the date range (server-side, not title-only).
        // If both search and tag are active, send search; tag post-filters client-side.
        const sq = NbNav.searchQuery?.trim();
        const tq = NbNav.tagsQuery?.trim();
        const serverQ = sq || tq || '';
        if (serverQ) params.set('q', serverQ);

        const content = document.getElementById('nb-preview-content');
        document.getElementById('nb-preview-toolbar').hidden = true;

        try {
            const r = await fetch('/api/cal?' + params);
            const d = await r.json();
            const entries = d.entries || [];

            let notes = entries.map(e => {
                const isDone  = e.done;
                const isTodo  = e.title.startsWith('[ ]') || isDone;
                return {
                    selector:  e.selector,
                    title:     e.title.replace(/^\[.\]\s*/, ''),
                    filename:  e.title,
                    type:      isTodo ? 'todo' : 'note',
                    id:        e.selector.split(':').pop(),
                    excerpt:   e.date,
                    indicator: isDone ? '✔' : isTodo ? '○' : '',
                };
            });

            // If both search AND tag are active, the server only ran one of them —
            // apply the other as a client-side title filter.
            if (sq && tq) {
                const tqLower = tq.toLowerCase().replace(/^#/, '');
                notes = notes.filter(n => (n.title || '').toLowerCase().includes(tqLower));
            }

            if (seq !== _listSeq) return;
            renderList(notes);

            if (!notes.length) {
                content.innerHTML = '<div style="padding:40px;color:var(--text-muted)">No notes in this date range.</div>';
            } else if (_activeSelector && notes.some(n => n.selector === _activeSelector)) {
                // Active note is in the cal results — refresh its preview
                openNote(_activeSelector, false, { autoSelect: true });
            }
            // else: auto-select already fired in renderList for the first item
        } catch (e) {
            console.error('runCal:', e);
        }
    }

    // ── Shared preview-pane display utilities ───────────────────────
    // Used by runGrep/the import flow below (still in this file) and by
    // NbSync (sync.js, tier-2d) via the NbMain.showCmdOutput/showPreviewLoading
    // exposures on the return object -- kept in the kernel rather than moved,
    // since ownership genuinely spans multiple satellites, not just Sync.

    function _showPreviewLoading() {
        document.getElementById('nb-preview-toolbar').hidden = true;
        document.getElementById('nb-preview-content').innerHTML =
            '<div style="padding:40px;color:var(--text-muted)">Loading…</div>';
        document.getElementById('nb-editor-wrap').hidden = true;
    }

    function _showCmdOutput(cmd, text) {
        const content = document.getElementById('nb-preview-content');
        content.innerHTML = `<pre class="nb-cmd-output">${_esc(text)}</pre>`;
        document.getElementById('nb-preview-toolbar').hidden = true;
        _activeSelector = null;
    }

    // ── Grep ────────────────────────────────────────────────────────

    async function runGrep(opts) {
        if (!opts.pattern) {
            _showCmdOutput('g', '(enter a pattern above and press run ↵)');
            return;
        }
        const seq = ++_listSeq;
        _showPreviewLoading();
        const params = new URLSearchParams({ q: opts.pattern });
        params.set('notebook', opts.all ? '_all' : NbNav.notebook);
        // Context lines: opts.context (symmetric) or opts.before / opts.after (asymmetric)
        const B = opts.context > 0 ? opts.context : (opts.before || 0);
        const A = opts.context > 0 ? opts.context : (opts.after  || 0);
        if (B > 0) params.set('B', B);
        if (A > 0) params.set('A', A);
        if (opts.caseSensitive) params.set('sensitive', '1');
        if (opts.fixed)         params.set('fixed', '1');
        if (opts.word)          params.set('word',  '1');

        try {
            const r = await fetch('/api/grep?' + params);
            const d = await r.json();
            const notes = (d.results || []).map(res => ({
                selector:  res.selector,
                title:     res.title,
                type:      res.type || 'note',
                id:        res.id,
                indicator: res.indicator || '',
                excerpt:   null,
                grepLines: res.lines || [],
            }));
            if (seq !== _listSeq) return;
            renderList(notes);
            const content = document.getElementById('nb-preview-content');
            content.innerHTML = notes.length
                ? '<div style="padding:40px;color:var(--text-muted)">Select a result to preview.</div>'
                : '<div style="padding:40px;color:var(--text-muted)">No matches found.</div>';
            document.getElementById('nb-preview-toolbar').hidden = true;
        } catch (e) {
            console.error('runGrep:', e);
        }
    }

    // ── Util ───────────────────────────────────────────────────────

    function _esc(s) {
        return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
    }

    // Returns local YYYY-MM-DD, optionally offset by daysAhead.
    // Uses local time, not UTC, so dates are correct for any timezone.
    function _localDateStr(daysAhead = 0) {
        const d = new Date(Date.now() + daysAhead * 86400000);
        return `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
    }

    function resetAndLoad() {
        const searchEl = document.getElementById('nb-search');
        const clearEl  = document.getElementById('nb-search-clear');
        if (searchEl) searchEl.value = '';
        if (clearEl)  clearEl.hidden = true;
        clearTimeout(_searchTimer);
        loadNotes();
    }

    function showAbout() {
        document.getElementById('nb-preview-toolbar').hidden = true;
        const build = document.getElementById('nb-menu-build')?.textContent || '–';
        document.getElementById('nb-preview-content').innerHTML = `
            <div style="padding:48px 40px;max-width:480px">
                <h2 style="margin:0 0 .3em">nb-web</h2>
                <p style="color:var(--text-muted);margin:0 0 1.5em">
                    A lightweight PWA web interface for
                    <a href="https://github.com/xwmx/nb" style="color:var(--accent)">nb</a>.
                </p>
                <hr style="border:none;border-top:1px solid var(--border);margin:0 0 1.2em">
                <p style="font-size:13px;color:var(--text-muted)">Build: <code>${_esc(build)}</code></p>
                <p style="font-size:13px;color:var(--text-muted)">
                    Edit <code>cmds.txt</code> to customise the sidebar menu.
                </p>
            </div>`;
    }

    const _IMPORT_MAX_MB    = 25;
    const _IMPORT_MAX_FILES = 20;

    async function _importPaths(paths, notebookOverride, folderOverride) {
        if (!paths || !paths.length) return;
        _showPreviewLoading();
        const nb     = notebookOverride || (NbNav.notebook === '_all' ? 'home' : NbNav.notebook);
        const folder = folderOverride || '';
        try {
            const r = await fetch('/api/import', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ paths, notebook: nb, folder }),
            });
            const d = await r.json();
            const text = d.lines ? d.lines.join('\n')
                       : d.success ? '✓ Imported'
                       : `✗ ${d.error || 'failed'}`;
            _showCmdOutput('import', text);
        } catch(e) {
            _showCmdOutput('import', `✗ ${e}`);
        }
        NbNav.reexecute();
    }

    async function _importFiles(files, notebookOverride, folderOverride) {
        if (!files.length) return;

        // Client-side quantity guard
        if (files.length > _IMPORT_MAX_FILES) {
            _showCmdOutput('import',
                `✗ Too many files selected (${files.length}). Import at most ${_IMPORT_MAX_FILES} at a time.`);
            return;
        }

        // Client-side size guard (avoids sending obviously oversized files)
        const tooBig = files.filter(f => f.size > _IMPORT_MAX_MB * 1024 * 1024);
        if (tooBig.length) {
            _showCmdOutput('import',
                tooBig.map(f => `✗ ${f.name}: exceeds ${_IMPORT_MAX_MB} MB limit`).join('\n'));
            return;
        }

        _showPreviewLoading();
        const nb     = notebookOverride || (NbNav.notebook === '_all' ? 'home' : NbNav.notebook);
        const folder = folderOverride || '';
        const lines = [];
        for (const file of files) {
            const fd = new FormData();
            fd.append('file', file);
            fd.append('notebook', nb);
            if (folder) fd.append('folder', folder);
            try {
                const r = await fetch('/api/import', { method: 'POST', body: fd });
                const d = await r.json();
                lines.push(d.success ? `✓ ${file.name}` : `✗ ${file.name}: ${d.error || d.stderr || 'failed'}`);
            } catch(e) {
                lines.push(`✗ ${file.name}: ${e}`);
            }
        }
        _showCmdOutput('import', lines.join('\n'));
        NbNav.reexecute();
    }

    function doLinkFile() {
        const nb     = NbNav.notebook === '_all' ? 'home' : NbNav.notebook;
        const folder = NbNav.notebook === '_all' ? '' : NbNav.folder;
        const dest   = folder ? `${nb}/${folder}` : nb;

        // Build a small inline prompt in the preview area
        const previewContent = document.getElementById('nb-preview-content');
        const previewToolbar = document.getElementById('nb-preview-toolbar');
        if (!previewContent) return;
        previewToolbar.hidden = true;
        previewContent.innerHTML = `
            <div style="padding:48px 40px;max-width:560px">
                <h2 style="margin:0 0 .3em">Link file into notebook</h2>
                <p style="color:var(--text-muted);font-size:0.88em;margin:0 0 1.6em">
                    Creates a symlink in <strong>${_esc(dest)}</strong> pointing at a file on your filesystem.
                    Edits through nb-web will modify the original file.
                </p>
                <label style="display:block;font-size:0.8em;color:var(--text-muted);margin-bottom:4px">
                    Filesystem path
                </label>
                <input id="nb-link-path" type="text"
                    placeholder="/home/you/project/README.md  or  ~/notes/journal.md"
                    autocomplete="off" spellcheck="false"
                    style="width:100%;background:var(--bg3);border:1px solid var(--border);
                           color:var(--text);border-radius:4px;padding:7px 10px;
                           font-family:var(--font-mono);font-size:0.88em;box-sizing:border-box">
                <label style="display:block;font-size:0.8em;color:var(--text-muted);margin:12px 0 4px">
                    Name in ${_esc(dest)}
                </label>
                <input id="nb-link-name" type="text"
                    placeholder="suggested from the path above"
                    autocomplete="off" spellcheck="false"
                    style="width:100%;background:var(--bg3);border:1px solid var(--border);
                           color:var(--text);border-radius:4px;padding:7px 10px;
                           font-family:var(--font-mono);font-size:0.88em;box-sizing:border-box">
                <div style="display:flex;gap:8px;margin-top:1.2em;align-items:center">
                    <button id="nb-link-btn" class="nb-btn-primary" style="padding:7px 20px">Link</button>
                    <span id="nb-link-status" style="font-size:0.85em;color:var(--text-muted)"></span>
                </div>
            </div>`;

        const pathInput = document.getElementById('nb-link-path');
        const nameInput = document.getElementById('nb-link-name');
        const status    = document.getElementById('nb-link-status');
        pathInput.focus();

        // Suggested name (<project>-<filename>, via git-repo-root detection
        // server-side) fills in automatically as the path is typed, but only
        // until the user actually touches the name field themselves -- after
        // that their choice is left alone.
        let nameEdited = false;
        nameInput.addEventListener('input', () => { nameEdited = true; });

        let suggestTimer = null;
        pathInput.addEventListener('input', () => {
            if (nameEdited) return;
            clearTimeout(suggestTimer);
            suggestTimer = setTimeout(async () => {
                const path = pathInput.value.trim();
                if (!path || nameEdited) return;
                try {
                    const r = await fetch('/api/link-file/suggest-name?path=' + encodeURIComponent(path));
                    const d = await r.json();
                    if (!nameEdited && d.name) nameInput.value = d.name;
                } catch (e) { /* best-effort suggestion, ignore failures */ }
            }, 300);
        });

        async function doLink() {
            const path = pathInput.value.trim();
            const name = nameInput.value.trim();
            if (!path) { status.textContent = 'Enter a path first'; return; }
            status.textContent = 'Linking…';
            status.style.color = '';
            try {
                const r = await fetch('/api/link-file', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path, notebook: nb, name, folder }),
                });
                const d = await r.json();
                if (d.success) {
                    status.textContent = `✓ Linked ${d.name}`;
                    status.style.color = 'var(--accent)';
                    NbNav.reexecute();
                } else {
                    status.textContent = `✗ ${d.error}`;
                    status.style.color = 'var(--red)';
                }
            } catch(e) {
                status.textContent = `✗ ${e.message}`;
                status.style.color = 'var(--red)';
            }
        }

        document.getElementById('nb-link-btn').addEventListener('click', doLink);
        pathInput.addEventListener('keydown', e => { if (e.key === 'Enter') doLink(); });
    }

    function _bindDropImport() {
        const overlay = document.getElementById('nb-drop-overlay');
        if (!overlay) return;

        // Capture drag events at document level so they fire even in Epiphany/WebKit
        document.addEventListener('dragenter', e => {
            if (!e.dataTransfer?.types.includes('Files')) return;
            e.preventDefault();
            overlay.classList.add('nb-drop-active');
        }, true);

        document.addEventListener('dragover', e => {
            if (!e.dataTransfer?.types.includes('Files')) return;
            e.preventDefault();
            e.dataTransfer.dropEffect = 'copy';
        }, true);

        // Hide when drag leaves the browser window (relatedTarget is null at window edge)
        document.addEventListener('dragleave', e => {
            if (e.relatedTarget === null) overlay.classList.remove('nb-drop-active');
        }, true);

        overlay.addEventListener('drop', e => {
            e.preventDefault();
            overlay.classList.remove('nb-drop-active');
            const files = [...e.dataTransfer.files];
            if (files.length) _importFiles(files);
        });

        // Also handle drops that land outside the overlay (belt-and-suspenders)
        document.addEventListener('drop', e => {
            if (e.target === overlay) return;
            e.preventDefault();
            overlay.classList.remove('nb-drop-active');
            const files = [...e.dataTransfer.files];
            if (files.length) _importFiles(files);
        }, true);
    }

    // Fetch a note, render it (including tw/hl/csv codeblocks) in an off-screen
    // container, and return { title, html } with interactive controls stripped.
    // Used by bulk export to produce rendered output for each selected note.
    async function _renderNoteHtml(selector) {
        try {
            const r = await fetch('/api/note?selector=' + encodeURIComponent(selector));
            if (!r.ok) return null;
            const d = await r.json();
            if (d.body == null) return null;

            const container = document.createElement('div');
            container.style.cssText = 'position:fixed;left:-9999px;top:0;width:800px;visibility:hidden;pointer-events:none';
            document.body.appendChild(container);

            const inner = document.createElement('div');
            inner.className = 'nb-rendered';
            inner.innerHTML = _renderMarkdown(d.body, selector);
            container.appendChild(inner);

            _renderCsvBlocks(container);
            await NbWeb.renderCodeblocks(container);

            const clone = container.cloneNode(true);
            document.body.removeChild(container);
            clone.querySelectorAll('button, form, .nb-spin').forEach(el => el.remove());

            return { title: d.title || d.filename || selector, html: clone.innerHTML };
        } catch { return null; }
    }

    // ── Account page ────────────────────────────────────────────────

    const _LEVEL_DESC = {
        guest:  'Read-only access to public notes.',
        user:   'Create and edit notes in assigned notebooks.',
        office: 'Extended access: accounting features and reports.',
        admin:  'Full admin: manage notebooks, users, and settings.',
        tech:   'Unrestricted system access.',
    };

    async function runAccount() {
        const content = document.getElementById('nb-preview-content');
        document.getElementById('nb-preview-toolbar').hidden = true;
        document.getElementById('nb-list-empty').hidden = true;
        document.getElementById('nb-count').textContent = '';
        content.innerHTML = '<div style="padding:40px;color:var(--text-muted)">Loading…</div>';

        try {
            const [meRes, exRes] = await Promise.all([
                fetch('/api/me'),
                fetch('/api/me/exclusive'),
            ]);
            const me = await meRes.json();
            const ex = exRes.ok ? (await exRes.json()).notes || [] : [];

            const levelDesc = _LEVEL_DESC[me.level] || me.level;
            const nbs = (me.notebooks || []);

            const contactLink = me.contact_selector
                ? ` <a href="#" class="nb-acct-contact" data-sel="${_esc(me.contact_selector)}" style="font-size:11px;color:var(--text-dim)">→ contact</a>`
                : '';

            const exRows = ex.length
                ? ex.map(n => `<li><a href="#" class="nb-acct-excl" data-sel="${_esc(n.selector)}">${_esc(n.title)}</a> <span style="color:var(--text-dim);font-size:11px">${_esc(n.notebook)}</span></li>`).join('')
                : '<li style="color:var(--text-dim)">None found.</li>';

            content.innerHTML = `
<div class="nb-account-page" style="padding:28px 32px;max-width:520px">

  <h2 style="margin:0 0 20px;font-size:18px">Account</h2>

  <section class="nb-acct-section" style="margin-bottom:24px">
    <div style="display:grid;grid-template-columns:max-content 1fr;gap:6px 16px;font-size:13px;align-items:baseline">
      <span style="color:var(--text-dim)">Name</span>      <span><strong id="nb-acct-name-display">${_esc(me.name || me.username)}</strong>${contactLink}</span>
      <span style="color:var(--text-dim)">Username</span>  <code>${_esc(me.username)}</code>
      <span style="color:var(--text-dim)">Level</span>     <span><code>${_esc(me.level)}</code> <span style="color:var(--text-dim);font-size:11px">— ${_esc(levelDesc)}</span></span>
      <span style="color:var(--text-dim)">Notebooks</span> <span>${nbs.length ? nbs.map(n => `<code style="margin-right:4px">${_esc(n)}</code>`).join('') : '<span style="color:var(--text-dim)">all</span>'}</span>
    </div>
  </section>

  <section class="nb-acct-section" style="margin-bottom:24px">
    <h3 style="font-size:13px;font-weight:600;margin:0 0 10px">Edit name</h3>
    <div style="display:flex;gap:8px;align-items:center">
      <input id="nb-acct-name" type="text" value="${_esc(me.name || me.username)}"
             style="flex:1;padding:5px 8px;font-size:13px;border:1px solid var(--border);border-radius:4px;background:var(--bg);color:var(--text)">
      <button id="nb-acct-name-save" class="nb-btn" style="font-size:12px">Save</button>
    </div>
    <div id="nb-acct-name-msg" style="font-size:11px;margin-top:4px;min-height:14px"></div>
  </section>

  <section class="nb-acct-section" style="margin-bottom:24px">
    <h3 style="font-size:13px;font-weight:600;margin:0 0 10px">Change password</h3>
    <div style="display:grid;gap:6px">
      <input id="nb-acct-pw-cur"  type="password" placeholder="Current password" autocomplete="current-password"
             style="padding:5px 8px;font-size:13px;border:1px solid var(--border);border-radius:4px;background:var(--bg);color:var(--text)">
      <input id="nb-acct-pw-new"  type="password" placeholder="New password" autocomplete="new-password"
             style="padding:5px 8px;font-size:13px;border:1px solid var(--border);border-radius:4px;background:var(--bg);color:var(--text)">
      <input id="nb-acct-pw-new2" type="password" placeholder="Confirm new password" autocomplete="new-password"
             style="padding:5px 8px;font-size:13px;border:1px solid var(--border);border-radius:4px;background:var(--bg);color:var(--text)">
      <button id="nb-acct-pw-save" class="nb-btn" style="font-size:12px;width:max-content">Change password</button>
    </div>
    <div id="nb-acct-pw-msg" style="font-size:11px;margin-top:4px;min-height:14px"></div>
  </section>

  <section class="nb-acct-section">
    <h3 style="font-size:13px;font-weight:600;margin:0 0 8px">Your exclusive notes <span style="font-weight:normal;color:var(--text-dim);font-size:11px">— access: ${_esc(me.username)}</span></h3>
    <ul style="list-style:none;padding:0;margin:0;font-size:12px;display:grid;gap:4px">${exRows}</ul>
  </section>

</div>`;

            // Name save
            content.querySelector('#nb-acct-name-save').addEventListener('click', async () => {
                const name = content.querySelector('#nb-acct-name').value.trim();
                const msg  = content.querySelector('#nb-acct-name-msg');
                if (!name) { msg.textContent = 'Name cannot be empty.'; msg.style.color = 'var(--red)'; return; }
                const r = await fetch('/api/me', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ name }),
                });
                const d = await r.json();
                if (d.success) {
                    msg.textContent = 'Saved.';
                    msg.style.color = 'var(--green)';
                    content.querySelector('#nb-acct-name-display').textContent = name;
                    NbAuth?.bust?.();
                } else {
                    msg.textContent = d.error || 'Error.';
                    msg.style.color = 'var(--red)';
                }
            });

            // Password save
            content.querySelector('#nb-acct-pw-save').addEventListener('click', async () => {
                const cur  = content.querySelector('#nb-acct-pw-cur').value;
                const pw1  = content.querySelector('#nb-acct-pw-new').value;
                const pw2  = content.querySelector('#nb-acct-pw-new2').value;
                const msg  = content.querySelector('#nb-acct-pw-msg');
                if (!cur || !pw1) { msg.textContent = 'Fill in current and new password.'; msg.style.color = 'var(--red)'; return; }
                if (pw1 !== pw2)  { msg.textContent = 'New passwords do not match.';       msg.style.color = 'var(--red)'; return; }
                const r = await fetch('/api/me', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ current_password: cur, new_password: pw1 }),
                });
                const d = await r.json();
                if (d.success) {
                    msg.textContent = 'Password changed.';
                    msg.style.color = 'var(--green)';
                    content.querySelector('#nb-acct-pw-cur').value  = '';
                    content.querySelector('#nb-acct-pw-new').value  = '';
                    content.querySelector('#nb-acct-pw-new2').value = '';
                } else {
                    msg.textContent = d.error || 'Error.';
                    msg.style.color = 'var(--red)';
                }
            });

            // Contact card link
            content.querySelectorAll('.nb-acct-contact, .nb-acct-excl').forEach(a => {
                a.addEventListener('click', e => {
                    e.preventDefault();
                    openNote(a.dataset.sel);
                });
            });

        } catch(e) {
            content.innerHTML = `<div style="padding:40px;color:var(--red)">Failed to load account: ${_esc(String(e))}</div>`;
        }
    }

    const _HISTORY_CMD_LABELS = { account: 'Account', plugins: 'Plugins', 'nb-notebooks': 'Notebooks', templates: 'Templates', contacts: 'Contacts' };

    async function _historyEntryLabel(entry) {
        if (entry.cmd) return _HISTORY_CMD_LABELS[entry.cmd] || entry.cmd;
        const sel = entry.sel;
        if (_wikilinkCache.has(sel)) return _wikilinkCache.get(sel);
        try {
            const r = await fetch('/api/note?selector=' + encodeURIComponent(sel));
            if (r.ok) {
                const d = await r.json();
                const title = d.meta?.alias || d.title || d.filename || sel;
                _wikilinkCache.set(sel, title);
                return title;
            }
        } catch (e) { /* fall through */ }
        return sel;
    }

    // Renders the full back/current/forward stack as a clickable timeline, most-recent first.
    // Clicking jumps via normal navigation (openNote/activateCmd) rather than surgically
    // rebuilding the stacks -- the jumped-to entry becomes the new "current" and the old
    // current gets pushed onto history, same as clicking any other note or menu link.
    async function runHistory() {
        document.getElementById('nb-preview-toolbar').hidden = true;
        document.getElementById('nb-list-empty').hidden = true;
        document.getElementById('nb-count').textContent = '';
        const content = document.getElementById('nb-preview-content');
        content.innerHTML = '<div id="nb-welcome"><h2>History</h2><p>Loading…</p></div>';

        const cur = _currentHistoryEntry();
        const timeline = [
            ..._future.slice().reverse().map(entry => ({ entry, kind: 'forward' })),
            ...(cur ? [{ entry: cur, kind: 'current' }] : []),
            ..._history.slice().reverse().map(entry => ({ entry, kind: 'back' })),
        ];

        if (!timeline.length) {
            content.innerHTML = '<div id="nb-welcome"><h2>History</h2><p>No navigation history yet.</p></div>';
            return;
        }

        const labels = await Promise.all(timeline.map(t => _historyEntryLabel(t.entry)));
        document.getElementById('nb-count').textContent = `${timeline.length} entr${timeline.length !== 1 ? 'ies' : 'y'}`;

        const rows = timeline.map((t, i) => {
            const icon = t.kind === 'forward' ? '↷' : t.kind === 'back' ? '↶' : '●';
            const curStyle = t.kind === 'current' ? ';font-weight:600' : '';
            return t.kind === 'current'
                ? `<li style="padding:4px 0${curStyle}"><span style="color:var(--text-dim);display:inline-block;width:1.4em">${icon}</span>${_esc(labels[i])} <span style="color:var(--text-dim);font-size:11px">(current)</span></li>`
                : `<li style="padding:4px 0"><span style="color:var(--text-dim);display:inline-block;width:1.4em">${icon}</span><a href="#" class="nb-history-link" data-idx="${i}">${_esc(labels[i])}</a></li>`;
        }).join('');

        content.innerHTML = `
<div class="nb-history-page" style="padding:28px 32px;max-width:560px">
  <h2 style="margin:0 0 20px;font-size:18px">History</h2>
  <ul style="list-style:none;padding:0;margin:0;font-size:13px">${rows}</ul>
</div>`;

        content.querySelectorAll('.nb-history-link').forEach(a => {
            a.addEventListener('click', e => {
                e.preventDefault();
                const entry = timeline[Number(a.dataset.idx)].entry;
                if (entry.cmd) NbNav.activateCmd(entry.cmd);
                else openNote(entry.sel, true, entry.scrollTop ? { restoreScrollTop: entry.scrollTop } : {});
            });
        });
    }

    function setFoldersFirst(val) {
        _foldersFirst = val;
        localStorage.setItem('nb-folders-first', val);
        if (_lastNotes?.length) renderList(_getSortedNotes(_lastNotes), true);
    }

    return { init, loadNotes, resetAndLoad, resetSort, search, openNote,
             insertBeforeToday: _insertBeforeToday,
             openToday: NbNoteActions.openToday,
             showAddForm: NbNoteActions.showAddForm,
             addNote: NbNoteActions.addNote,
             addEncryptedNote: NbNoteActions.addEncryptedNote,
             encPassword: () => _encPassword,
             // Kernel-state setters exposed for satellite extractions (design doc §2) —
             // added lazily, one per extraction that provably needs to touch shared
             // state it doesn't own.
             setEncPassword: pw => { _encPassword = pw; },
             clearActiveSelector: () => { _activeSelector = null; },
             setActiveNote: note => { _activeNote = note; },
             setNoAutoSelect: v => { _noAutoSelect = v; },
             clearSearchTimer: () => { clearTimeout(_searchTimer); },
             setSearchTimer: id => { _searchTimer = id; },
             // Notebooks-settings sort mode -- kernel-owned because kernel's own
             // _applyNbSort (still here, called by NbUiChrome's moved dropdown-
             // building code) also writes it, and notebooks-page.js already reads
             // it through this getter from a prior tier. Same shape as getSortMode
             // below for the plain note-list sort.
             getNbSortMode: () => _nbSortMode,
             applyNbSort: _applyNbSort,
             getSortMode: () => _sortMode,
             applySort: _applySort,
             // Tier 4 (UI chrome, 2026-07-08) — kernel-owned state/functions the
             // extracted satellite (ui-chrome.js) needs to reach back for. Sets/objects
             // are exposed as live references (satellite calls .has/.add/.delete
             // directly, same pattern as selectedSelectors below); primitives get
             // paired get/set. _pinnedSelectors/_undoBuffer/_pendingDeletes stay
             // kernel-declared because kernel code elsewhere (openNote, _populateEditor,
             // _deleteNote/loadNotes) reads or writes them too -- only _selectedSelectors/
             // _lastClickedIdx/_isFullscreen were satellite-exclusive and fully
             // privatized into NbUiChrome instead.
             getListDisplayMode: () => _listDisplayMode,
             setListDisplayMode: v => { _listDisplayMode = v; },
             getKbPane: () => _kbPane,
             setKbPane: _setKbPane,
             getLastNotes: () => _lastNotes,
             pinnedSelectors: () => _pinnedSelectors,
             undoBuffer: () => _undoBuffer,
             pendingDeletes: () => _pendingDeletes,
             reRenderList: () => renderList(_getSortedNotes(_lastNotes), true),
             resolveWikilinks: container => _resolveWikilinks(container),
             resolveWikilinkSelector: sel => _resolveWikilinkSelector(sel),
             deleteNote: _deleteNote,
             // List-generation counter -- genuinely cross-cutting (kernel loadNotes/
             // search, and not-yet-extracted runCal/runGrep, all increment/check it
             // too), so it stays a private kernel counter behind two narrow intent-
             // named operations rather than a raw get/set of the value itself.
             bumpListSeq: () => ++_listSeq,
             isStaleListSeq: seq => seq !== _listSeq,
             // Generic preview-pane display / rendering utilities -- exposed here (not
             // moved) because they're genuinely shared across satellites and kernel code
             // alike: showCmdOutput/showPreviewLoading are called by NbSync (sync.js) and
             // by runGrep/the import flow (still in this file, Grep/Util sections);
             // parseMarkdownStatic is called by NbPluginsPage (plugins-page.js), by
             // NbTemplates (templates.js), and by kernel renderPreview.
             showCmdOutput: _showCmdOutput,
             showPreviewLoading: _showPreviewLoading,
             parseMarkdownStatic: _parseMarkdownStatic,
             runCmd: NbSync.runCmd,
             runPlugins: NbPluginsPage.runPlugins,
             runNbNotebooks: NbNotebooksPage.runNbNotebooks,
             runTemplates: NbTemplates.runTemplates,
             loadTemplatesForAdd: NbTemplates.loadTemplatesForAdd,
             runCal, runGrep, runAccount, runHistory,
             showNbGitLog: NbSync.showNbGitLog, showNbGitWire: NbSync.showNbGitWire,
             doLinkFile, showAbout, openEditor: _openEditor, closeEditor: _closeEditor, saveNote: _saveNote,
             isEditing: () => _editing,
             setFoldersFirst,
             importFiles: (files, nb, folder) => _importFiles(files, nb, folder),
             importPaths: (paths, nb, folder) => _importPaths(paths, nb, folder),
             exportFormats: NbUiChrome.exportFormats,
             doPrint: NbUiChrome.doPrint,
             clearNote,
             activeSelector: () => _activeSelector,
             activeNote:     () => _activeNote,
             showPageHelp,
             showContextHelp,
             activeType:     () => _activeType,
             activeFilename: () => _activeFilename,
             selectedSelectors: () => NbUiChrome.selectedSelectors(),
             clearSelection: NbUiChrome.clearSelection,
             deselect: sel => NbUiChrome.deselect(sel),
             renderNoteHtml: _renderNoteHtml,
             renderMarkdown:  (body, sel)       => _renderMarkdown(body, sel),
             enrichRendered:  (container, note) => _enrichRendered(container, note),
             wireContainer:   (container, note) => _wireContainer(container, note),
             fetchContainer:  (container, note) => _fetchContainer(container, note),
             bustNoteCache:   sel => { if (sel) _bustCache(sel); else _noteCache.clear(); },
             matchTagColor:   _matchTagColor,
             matchTagColors:  _matchTagColors };
})();

document.addEventListener('DOMContentLoaded', async () => {
    await NbWeb.loadLocale();
    NbWeb.applyI18n();
    await NbWeb._loadPlugins();
    await NbWeb._init();
    NbMain.init();
    NbDialog.init();
    NbTheme.init();
    document.getElementById('nb-mode-toggle')
        ?.addEventListener('click', () => NbTheme.toggleMode());
});
