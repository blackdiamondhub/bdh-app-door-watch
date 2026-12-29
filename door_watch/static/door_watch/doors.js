/* Door Alerts: door cards and the Close hold, shared by the app page and the
 * pop-up. ES5 (the kiosk is an Android 9 WebView). Cards are keyed by entity
 * id and updated in place, so a poll never interrupts a hold in progress.
 *
 *   doorWatch.start({list, stateUrl, closeUrl, csrf, compact, onState, interval})
 */
(function () {
    'use strict';
    var ICONS = {
        warn: '<path d="M12 3.5 2.5 20h19L12 3.5z"/><path d="M12 10v4.5"/><path d="M12 17.5v.01"/>',
        check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
        down: '<path d="M12 4v15"/><path d="M6 13l6 6 6-6"/>',
        clock: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5V12l3 2"/>',
        info: '<circle cx="12" cy="12" r="8.5"/><path d="M12 11v5.5"/><path d="M12 7.8v.01"/>',
        x: '<path d="M6.5 6.5l11 11M17.5 6.5l-11 11"/>',
        bang: '<circle cx="12" cy="12" r="8.5"/><path d="M12 7.5v5.5"/><path d="M12 16.3v.01"/>',
        garage: '<path d="M3 10.5 12 4l9 6.5V20H3z"/><path d="M7 20v-7.5h10V20"/><path d="M7 16h10"/>',
        door: '<path d="M6 20.5V3.5h12v17"/><path d="M4 20.5h16"/><path d="M14.5 12v.01"/>'
    };
    // Rule 60: a refusal an admin can fix gets the amber triangle; a guest's the grey info.
    var TONE_ICON = {ok: 'check', err: 'x', warn: 'warn', info: 'info'};
    // How long a failed Close shows on the hold before the hold goes back to
    // "Close garage door" and the result moves to a line under it.
    var ERR_MS = 9000;

    function svg(name, cls) {
        return '<svg class="' + (cls || 'dw-i') + '" viewBox="0 0 24 24" aria-hidden="true">' + ICONS[name] + '</svg>';
    }
    function esc(s) { var d = document.createElement('span'); d.textContent = s == null ? '' : String(s); return d.innerHTML; }
    function hold() { return window.bdh && window.bdh.hold; }

    function Board(opts) {
        this.o = opts;
        this.list = opts.list;
        this.cards = {};
        this.timer = 0;
        this.fails = 0;
        this.busy = false;
    }

    Board.prototype.card = function (row) {
        var c = this.cards[row.entity_id];
        if (c) return c;
        var el = document.createElement('div');
        el.className = 'dw-card';
        el.setAttribute('data-eid', row.entity_id);
        el.innerHTML =
            '<div class="dw-ic">' + svg(row.kind === 'cover' ? 'garage' : 'door') + '</div>' +
            '<div class="dw-main"><div class="dw-nm"></div>' +
            '<div class="dw-st"><span class="dw-pill"></span><span class="dw-sub"></span></div></div>' +
            '<div class="dw-act" hidden>' +
            '<button type="button" class="bdh-hold dw-hold" data-bdh-hold data-hold-variant="bar" data-hold-ms="3000"' +
            ' data-hold-pending="Sending" aria-label="Press and hold to close the garage door">' +
            '<span class="lbl">Close garage door</span></button>' +
            '<div class="dw-done" role="status" hidden>' + svg('check', 'dw-di') +
            '<div><b>Closed</b><span class="dw-dt"></span></div></div>' +
            '<div class="dw-msg" role="status" hidden></div></div>';
        c = {el: el, row: null, applied: '', btn: el.querySelector('.dw-hold'), act: el.querySelector('.dw-act'),
             msg: el.querySelector('.dw-msg'), done: el.querySelector('.dw-done')};
        var self = this;
        if (hold()) hold()(c.btn, function () { return self.press(c); });
        this.cards[row.entity_id] = c;
        return c;
    };

    Board.prototype.press = function (c) {
        var self = this;
        var eid = c.row && c.row.entity_id;
        self.tell('hold');
        return fetch(self.o.closeUrl, {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type': 'application/json', 'X-CSRFToken': self.o.csrf},
            body: JSON.stringify({entity_id: eid})
        }).then(function (r) {
            return r.json().then(function (j) { return {status: r.status, body: j}; },
                function () { return {status: r.status, body: {}}; });
        }).then(function (res) {
            var a = (res.body && res.body.attempt) || null;
            if (res.status === 403) {
                a = {state: 'forbidden', tone: 'warn', label: 'Not available', sub: 'This screen can\u2019t close doors now.'};
            } else if (!a) {
                a = {state: 'not_sent', tone: 'err', label: 'Not sent', sub: 'Couldn\u2019t reach the garage door. Try again.'};
            }
            c.applied = self.key(a);
            // A refusal isn't kept by the app: hold its line a while.
            c.keepUntil = a.started ? 0 : Date.now() + ERR_MS + 12000;
            setTimeout(function () { self.poll(); }, 600);
            return self.result(c, a);
        }, function () {
            setTimeout(function () { self.poll(); }, 600);
            // The request may or may not have reached the app: say so, never resend.
            self.tell('release');
            return {state: 'maybe', label: 'Not confirmed', sub: 'Check the garage door.', reset: 8000};
        });
    };

    Board.prototype.key = function (a) { return a ? (a.state + '|' + (a.started || '')) : ''; };

    /* What the hold shows for an attempt (or a refusal). */
    Board.prototype.result = function (c, a) {
        this.message(c, null);
        if (a.active) {
            if (a.state === 'waiting') return {state: 'ok', label: a.label, sub: a.sub, reset: 0};
            return 'pending';
        }
        this.tell('release');
        if (a.state === 'closed') { this.showDone(c, a); return 'idle'; }
        if (a.tone === 'err' && (a.age_s || 0) * 1000 >= ERR_MS) {
            // An older failure (a reload, another screen, after a restart):
            // straight to the line under the hold, no red replay.
            this.message(c, a);
            return 'idle';
        }
        if (a.tone === 'err') {
            // Red on the hold first; then the hold is ready again and the
            // result stays as a line under it.
            var self = this, key = c.applied;
            clearTimeout(c.errTimer);
            c.errUntil = Date.now() + ERR_MS;
            c.errTimer = setTimeout(function () {
                if (c.applied !== key) return;
                self.message(c, a);
                // The red is over: apply what the latest read says (e.g. greyed
                // out while the door is still going up) without waiting for a poll.
                if (c.row) self.update(c, c.row);
            }, ERR_MS + 50);
            return {state: 'err', label: a.label, sub: a.hold_sub || a.sub, reset: ERR_MS};
        }
        // Not available, not confirmed, unreachable, already closed: a line under the hold.
        this.message(c, a);
        return 'idle';
    };

    Board.prototype.message = function (c, a) {
        if (!a) { c.msg.hidden = true; c.msg.innerHTML = ''; c.msg.className = 'dw-msg'; return; }
        var tone = a.tone || 'info';
        // A failed Close's line carries its time: "Not closed · 12:10 PM".
        var head = a.label + (tone === 'err' && a.done_hm ? ' \u00b7 ' + a.done_hm : '');
        var html = svg(TONE_ICON[tone] || 'info', 'dw-mi') + '<div><b>' + esc(head) + '</b>' +
            (a.sub ? '<span>' + esc(a.sub) + '</span>' : '');
        if (a.link) {
            html += '<a class="dw-link" target="_top" href="' + esc(a.link) + '">' +
                esc(a.link_text || '') + '</a>';
        }
        c.msg.innerHTML = html + '</div>';
        c.msg.className = 'dw-msg ' + tone;
        c.msg.hidden = false;
    };

    /* "✓ Closed" and its time (the hub's time zone, from the server) in
     * place of the hold: a result, not a greyed-out button. */
    Board.prototype.showDone = function (c, a) {
        c.done.querySelector('.dw-dt').textContent = (a && a.done_hm) || '';
        c.done.hidden = false;
        c.btn.hidden = true;
        this.message(c, null);
    };

    Board.prototype.update = function (c, row) {
        c.row = row;
        var el = c.el;
        el.className = 'dw-card' + (row.closed ? ' gone' : '') + ' st-' + row.state;
        el.querySelector('.dw-nm').textContent = row.name;
        var p = row.pill || {};
        var pill = el.querySelector('.dw-pill');
        pill.className = 'dw-pill ' + (p.tone || 'slate');
        pill.innerHTML = svg(p.icon || 'clock') + '<span>' + esc(p.word) + '</span>';
        el.querySelector('.dw-sub').textContent = row.sub || '';
        el.querySelector('.dw-ic').className = 'dw-ic ' + (p.tone || 'slate');

        var h = row.hold;
        var a = row.attempt;
        if (!h && !(a && a.state === 'closed')) { c.act.hidden = true; return; }
        c.act.hidden = false;
        var k = this.key(a);
        if (a && k !== c.applied) {
            // Another screen pressed it, or the door moved on: show where it is.
            c.applied = k;
            var r = this.result(c, a);
            if (hold()) {
                if (typeof r === 'string') hold().state(c.btn, r);
                else hold().state(c.btn, r.state, {label: r.label, sub: r.sub, reset: r.reset});
            }
        } else if (!a && c.applied && !(c.keepUntil > Date.now())) {
            c.applied = '';
            if (hold() && c.btn.getAttribute('data-hold') !== 'holding') hold().state(c.btn, 'idle');
        }
        var settled = !a || !a.active;
        var blocked = !!(h && !h.enabled && !h.busy && settled);
        var done = !!(a && a.state === 'closed');
        if (done) this.showDone(c, a);
        else { c.done.hidden = true; c.btn.hidden = false; }
        // A failed Close shows in red on the hold first, even while the
        // door is going back up (which would otherwise grey the hold out).
        var showingErr = c.errUntil > Date.now();
        c.btn.disabled = !showingErr && (blocked || done);
        // Why the hold can't be used wins; then a failed attempt's result;
        // other lines (set by result()) stay until the attempt goes.
        if (showingErr) return;
        // A failed Close's line outlives the door going back up: it beats
        // "Opening", and goes only when the door closes or Close is held again.
        var failed = !!(a && !a.active && a.tone === 'err');
        if (blocked && !done && h.label && !(failed && row.raw === 'opening')) this.message(c, h);
        else if (failed) this.message(c, a);
        else if (!a && !(c.keepUntil > Date.now())) this.message(c, null);
    };

    Board.prototype.render = function (state) {
        var seen = {};
        var list = this.list;
        var self = this;
        (state.doors || []).forEach(function (row, i) {
            var c = self.card(row);
            seen[row.entity_id] = 1;
            self.update(c, row);
            if (list.children[i] !== c.el) list.insertBefore(c.el, list.children[i] || null);
        });
        Object.keys(this.cards).forEach(function (eid) {
            if (!seen[eid]) {
                var c = self.cards[eid];
                if (c.el.parentNode) c.el.parentNode.removeChild(c.el);
                delete self.cards[eid];
            }
        });
        list.setAttribute('data-count', String((state.doors || []).length));
        if (this.o.onState) this.o.onState(state);
    };

    Board.prototype.active = function () {
        var self = this;
        return Object.keys(this.cards).some(function (k) {
            var a = self.cards[k].row && self.cards[k].row.attempt;
            return a && a.active;
        });
    };

    Board.prototype.poll = function () {
        var self = this;
        if (self.busy) return;
        self.busy = true;
        clearTimeout(self.timer);
        fetch(self.o.stateUrl, {credentials: 'same-origin', cache: 'no-store'}).then(function (r) {
            if (!r.ok) throw new Error(r.status);
            return r.json();
        }).then(function (state) {
            self.fails = 0;
            self.render(state);
        }, function () {
            self.fails += 1;
            if (self.o.onError) self.o.onError(self.fails);
        }).then(function () {
            self.busy = false;
            var wait = self.active() ? 1000 : (self.o.interval || 5000);
            if (self.fails) wait = Math.min(30000, wait * Math.pow(2, Math.min(self.fails, 3)));
            self.timer = setTimeout(function () { self.poll(); }, wait);
        });
    };

    /* In the hub's pop-up: keep it open while a Close is in progress. */
    Board.prototype.tell = function (cmd) {
        if (this.o.popup && window !== window.parent) window.parent.postMessage({bdh: 1, type: 'alert', cmd: cmd}, '*');
    };

    window.doorWatch = {
        start: function (opts) {
            var b = new Board(opts);
            function go() {
                if (opts.initial) b.render(opts.initial);
                b.timer = setTimeout(function () { b.poll(); }, opts.initial ? (opts.interval || 5000) : 0);
            }
            // The runtime loads hold.js after the page's own scripts.
            if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go);
            else go();
            document.addEventListener('visibilitychange', function () { if (!document.hidden) b.poll(); });
            return b;
        },
        svg: svg
    };
})();
