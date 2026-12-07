/* Strata custom JavaScript */

// Theme management (light/dark toggle, defaults to browser preference)
(function() {
    var THEME_KEY = 'strata-theme';
    var html = document.documentElement;

    function getSystemTheme() {
        return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    }

    function getCurrentTheme() {
        return localStorage.getItem(THEME_KEY) || getSystemTheme();
    }

    function applyTheme(theme) {
        html.setAttribute('data-theme', theme);
    }

    // Apply immediately to prevent FOUC
    applyTheme(getCurrentTheme());

    document.addEventListener('DOMContentLoaded', function() {
        var checkbox = document.getElementById('mode-checkbox');
        if (!checkbox) return;

        checkbox.checked = (getCurrentTheme() === 'dark');

        checkbox.addEventListener('change', function() {
            html.classList.add('trans');
            var theme = checkbox.checked ? 'dark' : 'light';
            applyTheme(theme);
            localStorage.setItem(THEME_KEY, theme);
        });
    });

    // Respond to system preference changes when no stored preference
    window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', function() {
        if (!localStorage.getItem(THEME_KEY)) {
            var theme = getSystemTheme();
            applyTheme(theme);
            var checkbox = document.getElementById('mode-checkbox');
            if (checkbox) checkbox.checked = (theme === 'dark');
        }
    });
})();

// HTMX configuration
document.addEventListener('htmx:configRequest', function(event) {
    // Add timezone header to all HTMX requests
    event.detail.headers['X-Timezone'] = Intl.DateTimeFormat().resolvedOptions().timeZone;
});

// Flash messages fade 5 seconds after they arrive: with the page, or in a fragment
// (an out-of-band #flash-messages). htmx.onLoad runs for the page too.
htmx.onLoad(function(elt) {
    var flashes = elt.matches && elt.matches('.flash') ? [elt] : elt.querySelectorAll('.flash');
    flashes.forEach(function(flash) {
        setTimeout(function() {
            flash.style.transition = 'opacity 0.5s';
            flash.style.opacity = '0';
            setTimeout(function() {
                flash.remove();
            }, 500);
        }, 5000);
    });
});

// Full page requests send the browser timezone as a cookie (HTMX ones as a header,
// above; base.html's body hx-headers carries the CSRF token).
// A page rendered before the server knew the timezone (no cookie yet: the first page
// of a browser session) shows its times in UTC: load it once more, now that the
// cookie is set. Only when the cookie was stored, and once per session.
(function() {
    var tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    document.cookie = 'tz=' + tz + ';path=/;SameSite=Lax';
    if (!document.getElementById('tz-unknown')) { return; }
    if (document.cookie.indexOf('tz=') === -1 || sessionStorage.getItem('strata-tz-reload')) {
        return;
    }
    sessionStorage.setItem('strata-tz-reload', '1');
    location.reload();
})();

// An HTMX request that fails swaps nothing (htmx's default for 4xx/5xx): say why in
// #htmx-error instead, and clear it when the next request starts.
(function() {
    function box() { return document.getElementById('htmx-error'); }
    function show(text) {
        var b = box();
        if (!b) { return; }
        b.textContent = text;
        b.hidden = false;
    }
    document.addEventListener('htmx:beforeRequest', function() {
        var b = box();
        if (b) { b.hidden = true; b.textContent = ''; }
    });
    document.addEventListener('htmx:responseError', function(event) {
        var xhr = event.detail.xhr;
        var text = (xhr.responseText || '').trim();
        // A whole error page (a 500) says nothing readable here: give the status.
        if (!text || text.charAt(0) === '<') { text = xhr.statusText || 'the request failed'; }
        show('Not done (' + xhr.status + '): ' + text.slice(0, 500));
    });
    document.addEventListener('htmx:sendError', function() {
        show('Not done: Strata could not be reached. Check the connection and try again.');
    });
    document.addEventListener('click', function(event) {
        if (event.target.id === 'htmx-error') { event.target.hidden = true; }
    });
})();

// The Columns menu (reports/_columns.html, services/views). SortableJS moves a menu
// line by its handle; its `end` event bubbles to the menu's form, which posts it
// (hx-trigger). A table heading can be dragged as well: the headings' new order is
// written into the menu's lines (a column not shown keeps its place) and the form
// posts the same way. A click on a heading still sorts (no drag, no move).
htmx.onLoad(function(elt) {
    if (typeof Sortable === 'undefined') { return; }
    function within(selector) {
        return elt.matches && elt.matches(selector) ? [elt] : elt.querySelectorAll(selector);
    }
    within('.columns-list').forEach(function(list) {
        Sortable.create(list, { handle: '.drag-handle', animation: 150 });
    });
    within('tr.movable-headers').forEach(function(row) {
        Sortable.create(row, {
            animation: 150,
            delay: 200,
            delayOnTouchOnly: true,  // a finger on a heading still scrolls the table
            onEnd: function(event) {
                var form = document.querySelector('.columns-form');
                var list = form && form.querySelector('.columns-list');
                if (!list || event.oldIndex === event.newIndex) { return; }
                var order = Array.prototype.map.call(row.children, function(th) {
                    return th.dataset.column;
                });
                var lines = Array.prototype.slice.call(list.children);
                var byName = {};
                lines.forEach(function(li) { byName[li.dataset.column] = li; });
                var next = 0;
                lines = lines.map(function(li) {
                    return order.indexOf(li.dataset.column) >= 0 ? byName[order[next++]] : li;
                });
                lines.forEach(function(li) { list.appendChild(li); });
                htmx.trigger(form, 'end');
            }
        });
    });
});

// A form marked data-unsaved-warning (the report and datamodule forms): leaving the
// page while it holds changes that are not saved asks first, with the browser's own
// "Leave site?" prompt (Open, Format, Build now, a nav link ...). Its own submit is
// the save, so that never asks. Compared with what it held once the page was ready
// (CodeMirror and Tom Select write their values into the form's fields).
(function() {
    var guarded = [];
    function state(form) { return new URLSearchParams(new FormData(form)).toString(); }
    window.addEventListener('load', function() {
        document.querySelectorAll('form[data-unsaved-warning]').forEach(function(form) {
            var entry = { form: form, saved: state(form), saving: false };
            form.addEventListener('submit', function() { entry.saving = true; });
            // Saved in place over HTMX (S10): no page leaves, so the guard stays on;
            // a save that went through (the form-saved event) is the new snapshot.
            form.addEventListener('htmx:afterRequest', function() { entry.saving = false; });
            form.addEventListener('form-saved', function(event) {
                entry.saved = state(form);
                if (event.detail && event.detail.title) { document.title = event.detail.title; }
            });
            guarded.push(entry);
        });
    });
    window.addEventListener('beforeunload', function(event) {
        var unsaved = guarded.some(function(e) { return !e.saving && state(e.form) !== e.saved; });
        if (unsaved) {
            event.preventDefault();
            event.returnValue = '';
        }
    });
})();

// The Columns and ＋ Filter menus close on a press outside them (pointerdown, so a
// drag that ends outside the menu does not close it) and on Escape.
(function() {
    var OPEN = 'details.columns-menu[open], details.filter-menu[open]';
    document.addEventListener('pointerdown', function(event) {
        document.querySelectorAll(OPEN).forEach(function(menu) {
            if (!menu.contains(event.target)) { menu.open = false; }
        });
    });
    document.addEventListener('keydown', function(event) {
        if (event.key !== 'Escape') { return; }
        document.querySelectorAll(OPEN).forEach(function(menu) {
            var inside = menu.contains(document.activeElement);
            menu.open = false;
            if (inside) { menu.querySelector('summary').focus(); }
        });
    });
})();

// The Columns menu stays as it was across its own swap: open while it is used,
// closed when a heading was dragged with it shut.
document.addEventListener('htmx:configRequest', function(event) {
    var form = event.detail.elt;
    if (form.classList && form.classList.contains('columns-form')) {
        event.detail.parameters['menu_open'] = form.closest('details').open ? '1' : '';
    }
});

// The ＋ Filter menu (reports/_filter_menu.html): offer the comparisons that suit the
// chosen column's kind, and the value boxes the comparison needs (between: two;
// blank: none). The server checks again.
(function() {
    function fit(form) {
        var column = form.querySelector('[data-filter-column]');
        var op = form.querySelector('[data-filter-op]');
        var picked = column.options[column.selectedIndex];
        var kind = picked ? picked.dataset.kind : '';
        Array.prototype.forEach.call(op.options, function(o) {
            o.disabled = o.dataset.kinds.split(' ').indexOf(kind) < 0;
        });
        if (op.options[op.selectedIndex] && op.options[op.selectedIndex].disabled) {
            var first = Array.prototype.find.call(op.options, function(o) { return !o.disabled; });
            if (first) { op.value = first.value; }
        }
        form.querySelector('[data-value]').hidden = op.value === 'isnull';
        form.querySelector('[data-between]').hidden = op.value !== 'between';
    }
    htmx.onLoad(function(elt) {
        var forms = elt.matches && elt.matches('.filter-form') ? [elt] : elt.querySelectorAll('.filter-form');
        forms.forEach(fit);
    });
    document.addEventListener('change', function(event) {
        var form = event.target.closest && event.target.closest('.filter-form');
        if (form) { fit(form); }
    });
})();

// A [data-select-all] tick box ticks every row tick box of its form (Datamodules).
document.addEventListener('change', function(event) {
    var all = event.target;
    if (!all.matches || !all.matches('[data-select-all]')) { return; }
    all.form.querySelectorAll('input[type=checkbox][name=uuid]').forEach(function(box) {
        box.checked = all.checked;
    });
});

// A form with data-confirm asks before it submits (the post_button macro's confirm).
document.addEventListener('submit', function(event) {
    var message = event.target.getAttribute && event.target.getAttribute('data-confirm');
    if (message && !window.confirm(message)) event.preventDefault();
});

// Copy-to-clipboard for [data-copy] buttons (Excel and API-key links).
// navigator.clipboard needs a secure context (https/localhost); elsewhere the
// button is a no-op and the text stays selectable.
document.addEventListener('click', function(event) {
    var btn = event.target.closest('[data-copy]');
    if (!btn || !navigator.clipboard) return;
    navigator.clipboard.writeText(btn.getAttribute('data-copy')).then(function() {
        var original = btn.textContent;
        btn.textContent = 'Copied';
        setTimeout(function() { btn.textContent = original; }, 1500);
    });
});

// "Use in Excel": the format picker swaps the shown link and its Copy button.
document.addEventListener('change', function(event) {
    var select = event.target.closest('select.excel-format');
    if (!select) return;
    var box = select.closest('.excel-body');
    box.querySelector('.excel-url').textContent = select.value;
    box.querySelector('.excel-copy').setAttribute('data-copy', select.value);
});

// Hamburger menu on narrow screens (the CSS shows the button only there)
document.addEventListener('DOMContentLoaded', function() {
    var toggle = document.querySelector('.nav-toggle');
    var menu = document.getElementById('nav-menu');
    if (!toggle || !menu) return;

    function setOpen(open) {
        menu.classList.toggle('open', open);
        toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    toggle.addEventListener('click', function(e) {
        e.stopPropagation();
        setOpen(!menu.classList.contains('open'));
    });

    // Close on a tap outside it, or Escape
    document.addEventListener('click', function(e) {
        if (!menu.contains(e.target)) setOpen(false);
    });
    document.addEventListener('keydown', function(e) {
        if (e.key === 'Escape' && menu.classList.contains('open')) {
            setOpen(false);
            toggle.focus();
        }
    });
});

// A link to a section inside a closed <details> (e.g. #named-keys after creating a
// key there) opens it.
(function () {
    function openTarget() {
        var id = decodeURIComponent(location.hash.slice(1));
        var el = id && document.getElementById(id);
        if (!el) { return; }
        var details = el.tagName === 'DETAILS' ? el : el.closest('details');
        if (details) { details.open = true; el.scrollIntoView(); }
    }
    document.addEventListener('DOMContentLoaded', openTarget);
    window.addEventListener('hashchange', openTarget);
})();

// A <select data-fills="<input name>"> fills that input of its form with the chosen
// option's data-local-name (a dependency: the last part of the datamodule's path; a
// connection: its name), unless someone typed a name of their own there.
document.addEventListener('change', function (e) {
    var sel = e.target;
    if (!(sel instanceof HTMLSelectElement) || !sel.dataset.fills || !sel.form) { return; }
    var input = sel.form.querySelector('[name="' + sel.dataset.fills + '"]');
    if (!input) { return; }
    var opt = sel.selectedOptions[0];
    var suggested = (opt && opt.dataset.localName) || '';
    if (input.value === '' || input.value === input.dataset.filled) {
        input.value = suggested;
        input.dataset.filled = suggested;
    }
});

// Rows added and removed by buttons (the report form's arguments):
// <button data-add-row="<template id>" data-into="<tbody id>"> appends a copy of the
// template's row; a [data-remove-row] button removes its own row. A template whose
// field names hold __N__ gets a number no other row of that body has had (the body's
// data-next, set by the server to its row count). The body then fires "rows-changed".
document.addEventListener('click', function (e) {
    var add = e.target.closest && e.target.closest('[data-add-row]');
    if (add) {
        var tpl = document.getElementById(add.dataset.addRow);
        var body = document.getElementById(add.dataset.into);
        if (tpl && body) {
            var row;
            if (tpl.innerHTML.indexOf('__N__') >= 0) {
                var n = Number(body.dataset.next || body.children.length);
                body.dataset.next = String(n + 1);
                var holder = document.createElement('tbody');
                holder.innerHTML = tpl.innerHTML.replace(/__N__/g, 'n' + n);
                row = holder.firstElementChild;
            } else {
                row = tpl.content.firstElementChild.cloneNode(true);
            }
            body.appendChild(row);
            body.dispatchEvent(new CustomEvent('rows-changed', { bubbles: true }));
            var first = row.querySelector('input');
            if (first) { first.focus(); }
        }
        return;
    }
    var remove = e.target.closest && e.target.closest('[data-remove-row]');
    if (remove) {
        var tr = remove.closest('tr');
        if (tr) {
            var parent = tr.parentElement;
            tr.remove();
            if (parent) { parent.dispatchEvent(new CustomEvent('rows-changed', { bubbles: true })); }
        }
    }
});

// Subtotal rows (templates/reports/_grid.html). In the rows view, ▾ hides its group's
// rows on this page: subtotals are footers, so they are the rows above it back to the
// previous subtotal of its level or an outer one; ▸ shows them again (not remembered).
// In a totals view, ▸ on a group's row loads that group's rows under it (its rows view,
// up to a page, then a link to all of them) and ▾ removes them.
(function () {
    function isFooterAtOrAbove(row, level) {
        return row.dataset.level !== undefined && Number(row.dataset.level) <= level &&
            (row.classList.contains('subtotal') || row.classList.contains('total'));
    }

    function setOpen(btn, open) {
        btn.setAttribute('aria-expanded', open ? 'true' : 'false');
        btn.textContent = open ? '▾' : '▸';
    }

    function toggleBlock(tr, btn) {
        var open = btn.getAttribute('aria-expanded') === 'true';
        var level = Number(tr.dataset.level);
        for (var row = tr.previousElementSibling; row && !isFooterAtOrAbove(row, level);
             row = row.previousElementSibling) {
            row.hidden = open;
        }
        setOpen(btn, !open);
    }

    // Rows view: ▾ / ▸ hide and show the rows above, on this page (no request).
    document.addEventListener('click', function (e) {
        var btn = e.target.closest && e.target.closest('.group-toggle');
        if (!btn || btn.hasAttribute('hx-get')) { return; }
        toggleBlock(btn.closest('tr'), btn);
    });

    // Totals view: ▸ is an htmx GET of the group's rows, put after its row
    // (reports/_group_rows.html); ▾ removes them again without a request.
    document.addEventListener('htmx:confirm', function (e) {
        var btn = e.target;
        if (!btn.classList || !btn.classList.contains('group-toggle') ||
            btn.getAttribute('aria-expanded') !== 'true') { return; }
        e.preventDefault();
        var tr = btn.closest('tr');
        while (tr.nextElementSibling && tr.nextElementSibling.classList.contains('group-rows')) {
            tr.nextElementSibling.remove();
        }
        setOpen(btn, false);
    });
    document.addEventListener('htmx:afterRequest', function (e) {
        var btn = e.detail.elt;
        if (btn.classList && btn.classList.contains('group-toggle') && e.detail.successful) {
            setOpen(btn, true);
        }
    });
})();
