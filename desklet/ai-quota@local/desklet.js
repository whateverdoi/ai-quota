// AI 额度 — Cinnamon desklet for OpenCode Go usage and DeepSeek balance.
//
// The desklet itself never talks to the network and never sees an API key.
// A small Python collector (poller.py) reuses the logins that OpenCode / pi
// already keep on disk, writes a token-free snapshot to
// ~/.cache/ai-quota/state.json, and this desklet only renders that snapshot.
// All countdowns tick locally once per second.

const Desklet = imports.ui.desklet;
const PopupMenu = imports.ui.popupMenu;
const Settings = imports.ui.settings;
const St = imports.gi.St;
const Clutter = imports.gi.Clutter;
const Gio = imports.gi.Gio;
const GLib = imports.gi.GLib;
const ByteArray = imports.byteArray;

const POLLER_NAME = "poller.py";
const STATE_NAME = "state.json";

const TICK_SECONDS = 1;
const REFRESH_TIMEOUT_MS = 60000;
const MIN_POLL_SPACING_MS = 5000;
const RESET_REFRESH_DELAY_MS = 15000;
const FRESH_STATE_MS = 60000;

const PROVIDER_ORDER = ["opencode_go", "deepseek"];
const WINDOW_LABELS = { rolling: "5 小时", weekly: "每周", monthly: "每月" };
const ERROR_HINTS = {
    no_auth: "请先登录 opencode 或 pi",
    auth: "登录可能已过期，请重新登录",
    rate_limit: "请求过于频繁，请稍后再试",
    network: "请检查网络后重试",
    bad_response: "服务返回了无法识别的内容",
    http: "服务暂时不可用，请稍后重试",
    internal: "请稍后点刷新重试",
};
const CURRENCY_SYMBOLS = { CNY: "¥", USD: "$", JPY: "¥", EUR: "€", GBP: "£" };
// Cairo RGBA values in 0..1; muted is used for reset/pending windows.
const SEVERITY_COLORS = {
    good: [0.341, 0.788, 0.541],
    warn: [0.910, 0.690, 0.290],
    bad: [0.941, 0.416, 0.388],
    muted: [0.561, 0.588, 0.651],
};

// ---------------------------------------------------------------- helpers

function pad2(number) {
    return number < 10 ? "0" + number : "" + number;
}

function formatClock(ms) {
    const date = new Date(ms);
    return pad2(date.getHours()) + ":" + pad2(date.getMinutes());
}

function isSameDay(first, second) {
    const a = new Date(first);
    const b = new Date(second);
    return a.getFullYear() === b.getFullYear() &&
        a.getMonth() === b.getMonth() &&
        a.getDate() === b.getDate();
}

function formatUpdated(ms, nowMs) {
    if (isSameDay(ms, nowMs)) return formatClock(ms);
    const date = new Date(ms);
    return pad2(date.getMonth() + 1) + "-" + pad2(date.getDate()) + " " + formatClock(ms);
}

// Text for a window reset that is still in the future.
function buildCountdownText(resetsAt, nowMs) {
    const totalMinutes = Math.ceil((resetsAt - nowMs) / 60000);
    const days = Math.floor(totalMinutes / 1440);
    const hours = Math.floor((totalMinutes % 1440) / 60);
    const minutes = totalMinutes % 60;
    if (days > 0) {
        return hours > 0
            ? days + " 天 " + hours + " 小时后重置"
            : days + " 天后重置";
    }
    if (hours > 0) {
        return minutes > 0
            ? hours + " 小时 " + minutes + " 分钟后重置"
            : hours + " 小时后重置";
    }
    return Math.max(1, minutes) + " 分钟后重置";
}

function formatPercent(value) {
    const number = Number(value);
    if (!isFinite(number)) return "–";
    const rounded = Math.round(number * 10) / 10;
    if (Math.abs(rounded - Math.round(rounded)) < 0.05) return Math.round(rounded) + "%";
    return rounded.toFixed(1) + "%";
}

function clampPercent(value) {
    const number = Number(value);
    if (!isFinite(number)) return 0;
    return Math.max(0, Math.min(100, number));
}

// Severity always describes how much room is left, even when the card is set
// to display used percentages.
function severityFor(remaining) {
    if (remaining < 20) return "bad";
    if (remaining <= 50) return "warn";
    return "good";
}

function formatMoney(currency, amount) {
    if (amount === null || amount === undefined) return "–";
    const text = String(amount);
    const code = typeof currency === "string" ? currency.toUpperCase() : "";
    const symbol = CURRENCY_SYMBOLS[code];
    if (symbol) return symbol + text;
    return code ? code + " " + text : text;
}

function clearContainer(container) {
    if (typeof container.destroy_all_children === "function") {
        container.destroy_all_children();
        return;
    }
    const children = container.get_children();
    for (let i = 0; i < children.length; i++) children[i].destroy();
}

// Rounded-rectangle sub-path for cairo.
function roundedRect(cr, x, y, width, height, radius) {
    const r = Math.min(radius, width / 2, height / 2);
    cr.newSubPath();
    cr.arc(x + width - r, y + r, r, -Math.PI / 2, 0);
    cr.arc(x + width - r, y + height - r, r, 0, Math.PI / 2);
    cr.arc(x + r, y + height - r, r, Math.PI / 2, Math.PI);
    cr.arc(x + r, y + r, r, Math.PI, Math.PI * 1.5);
    cr.closePath();
}

// A thin pill progress bar drawn with cairo.  St.DrawingArea reads its height
// from the .ai-quota-bar stylesheet rule and expands to the row width.
function createBar(fraction, color) {
    const area = new St.DrawingArea({ style_class: "ai-quota-bar", x_expand: true });
    area._fraction = fraction;
    area._color = color;
    area.connect("repaint", (widget) => {
        const cr = widget.get_context();
        const [width, height] = widget.get_surface_size();
        if (width <= 0 || height <= 0) {
            cr.$dispose();
            return;
        }
        const radius = height / 2;

        // Track
        cr.setSourceRGBA(1, 1, 1, 0.10);
        roundedRect(cr, 0, 0, width, height, radius);
        cr.fill();

        // Fill; keep at least a small pill whenever anything is left/used.
        const value = Math.max(0, Math.min(1, widget._fraction || 0));
        if (value > 0) {
            const fillWidth = Math.min(width, Math.max(height, width * value));
            const fill = widget._color || SEVERITY_COLORS.good;
            cr.setSourceRGBA(fill[0], fill[1], fill[2], 1);
            roundedRect(cr, 0, 0, fillWidth, height, Math.min(radius, fillWidth / 2));
            cr.fill();
        }
        cr.$dispose();
    });
    area.connect("notify::allocation", () => area.queue_repaint());
    return area;
}

// ---------------------------------------------------------------- desklet

class AiQuotaDesklet extends Desklet.Desklet {
    constructor(metadata, desklet_id) {
        super(metadata, desklet_id);

        this._state = null;
        this._stateRaw = null;
        this._stateUpdatedAt = 0;
        this._destroyed = false;
        this._tickId = 0;
        this._proc = null;
        this._refreshing = false;
        this._refreshStartedAt = 0;
        this._lastPollAttempt = 0;
        this._lastPollError = null;
        this._pollerMissing = false;
        this._pendingResetRefresh = false;
        this._countdowns = [];
        this._body = null;
        this._collapsed = {};

        this._card = new St.BoxLayout({ vertical: true, style_class: "ai-quota-card" });
        this.setContent(this._card);
        this.setHeader("AI 额度");

        this._menu.addAction("立即刷新", () => this._requestRefresh());
        this._menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._menu.addAction("展开全部", () => this._setAllCollapsed(false));
        this._menu.addAction("折叠全部", () => this._setAllCollapsed(true));

        this.settings = new Settings.DeskletSettings(this, this.metadata["uuid"], desklet_id);
        this.settings.bind("refresh-interval", "refreshInterval", () => this._onSettingsChanged());
        this.settings.bind("display-mode", "displayMode", () => this._onSettingsChanged());
        this.settings.bind("card-width", "cardWidth", () => this._onSettingsChanged());
        this.settings.bind("card-opacity", "cardOpacity", () => this._onSettingsChanged());
        this.settings.bind("show-updated", "showUpdated", () => this._onSettingsChanged());

        this._paths = this._resolvePaths();
        this._collapsed = this._loadCollapsedState();
        this._buildChrome();
        this._applySettings();
        this._loadStateFromDisk();
    }

    _resolvePaths() {
        return {
            stateFile: GLib.build_filenamev([GLib.get_user_cache_dir(), "ai-quota", STATE_NAME]),
            pollerFile: GLib.build_filenamev([GLib.get_user_data_dir(), "ai-quota", POLLER_NAME]),
            uiStateFile: GLib.build_filenamev([GLib.get_user_config_dir(), "ai-quota", "ui-state.json"]),
            python: GLib.find_program_in_path("python3") || "/usr/bin/python3",
        };
    }

    // ------------------------------------------------------------ chrome

    _buildChrome() {
        const header = new St.BoxLayout({ style_class: "ai-quota-header" });

        this._titleLabel = new St.Label({
            text: "AI 额度",
            style_class: "ai-quota-title",
            y_align: Clutter.ActorAlign.CENTER,
        });
        header.add_child(this._titleLabel);

        this._demoBadge = new St.Label({
            text: "演示数据",
            style_class: "ai-quota-demo-badge",
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._demoBadge.hide();
        header.add_child(this._demoBadge);

        this._updatedLabel = new St.Label({
            text: "",
            style_class: "ai-quota-updated",
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        });
        header.add_child(this._updatedLabel);

        this._refreshIcon = new St.Icon({
            icon_name: "view-refresh-symbolic",
            icon_size: 14,
        });
        this._refreshButton = new St.Button({
            style_class: "ai-quota-refresh",
            can_focus: true,
            reactive: true,
            track_hover: true,
            child: this._refreshIcon,
            y_align: Clutter.ActorAlign.CENTER,
        });
        this._refreshButton.connect("clicked", () => this._requestRefresh());
        header.add_child(this._refreshButton);

        this._body = new St.BoxLayout({ vertical: true, style_class: "ai-quota-body" });
        this._card.add_child(header);
        this._card.add_child(this._body);
    }

    _applySettings() {
        if (!this._card || this._destroyed) return;
        const width = Math.max(280, Math.min(480, Number(this.cardWidth) || 300));
        let alpha = Number(this.cardOpacity);
        if (!isFinite(alpha)) alpha = 0.92;
        alpha = Math.max(0.2, Math.min(1, alpha));
        this._card.set_width(width);
        this._card.set_style("background-color: rgba(24, 26, 33, " + alpha.toFixed(2) + ");");
        this._render();
    }

    _onSettingsChanged() {
        if (this._destroyed) return;
        this._applySettings();
    }

    // ------------------------------------------------------------ collapsed state

    _loadCollapsedState() {
        const collapsed = {};
        const text = this._readTextFile(this._paths.uiStateFile);
        if (!text) return collapsed;
        let data;
        try {
            data = JSON.parse(text);
        } catch (e) {
            return collapsed;
        }
        if (!data || typeof data !== "object" || !data.collapsed || typeof data.collapsed !== "object") {
            return collapsed;
        }
        for (const providerId in data.collapsed) {
            if (Object.prototype.hasOwnProperty.call(data.collapsed, providerId) &&
                data.collapsed[providerId] === true) {
                collapsed[providerId] = true;
            }
        }
        return collapsed;
    }

    _saveCollapsedState() {
        try {
            GLib.mkdir_with_parents(GLib.path_get_dirname(this._paths.uiStateFile), 0o700);
            const text = JSON.stringify({ version: 1, collapsed: this._collapsed }, null, 2) + "\n";
            Gio.File.new_for_path(this._paths.uiStateFile).replace_contents(
                ByteArray.fromString(text), null, false, Gio.FileCreateFlags.NONE, null);
        } catch (e) {
            global.logWarning("ai-quota: could not save collapsed state: " + (e && e.message ? e.message : e));
        }
    }

    _toggleCollapsed(providerId) {
        if (this._destroyed) return;
        if (this._collapsed[providerId] === true) delete this._collapsed[providerId];
        else this._collapsed[providerId] = true;
        this._saveCollapsedState();
        this._render();
    }

    _setAllCollapsed(collapse) {
        if (this._destroyed) return;
        if (collapse && this._state && this._state.providers) {
            const providerIds = Object.keys(this._state.providers);
            for (let i = 0; i < providerIds.length; i++) this._collapsed[providerIds[i]] = true;
        } else {
            this._collapsed = {};
        }
        this._saveCollapsedState();
        this._render();
    }

    // ------------------------------------------------------------ lifecycle

    on_desklet_added_to_desktop() {
        if (this._destroyed) return;
        if (this._tickId === 0) {
            this._tickId = GLib.timeout_add_seconds(
                GLib.PRIORITY_DEFAULT,
                TICK_SECONDS,
                () => {
                    if (this._destroyed) return GLib.SOURCE_REMOVE;
                    this._tick();
                    return GLib.SOURCE_CONTINUE;
                }
            );
        }
        this._render();
    }

    on_desklet_removed(deleteConfig) {
        this._destroyed = true;
        if (this._tickId > 0) {
            GLib.source_remove(this._tickId);
            this._tickId = 0;
        }
        this._proc = null;
    }

    // ------------------------------------------------------------ state I/O

    _readTextFile(path) {
        try {
            const [ok, contents] = Gio.File.new_for_path(path).load_contents(null);
            if (!ok || !contents) return null;
            return ByteArray.toString(contents);
        } catch (e) {
            return null;
        }
    }

    _parseState(text) {
        if (typeof text !== "string" || !text) return null;
        let data;
        try {
            data = JSON.parse(text);
        } catch (e) {
            return null;
        }
        if (!data || typeof data !== "object" || Array.isArray(data)) return null;
        if (!data.providers || typeof data.providers !== "object" || Array.isArray(data.providers)) return null;
        return data;
    }

    _loadStateFromDisk() {
        const text = this._readTextFile(this._paths.stateFile);
        this._stateRaw = text;
        this._state = text ? this._parseState(text) : null;
        this._stateUpdatedAt = this._state && typeof this._state.updated_at === "number"
            ? this._state.updated_at
            : 0;
        this._render();
    }

    // Returns true when a new usable snapshot was loaded.
    _checkStateFile() {
        const text = this._readTextFile(this._paths.stateFile);
        if (text === this._stateRaw) return false;
        if (text === null) {
            this._stateRaw = null;
            this._state = null;
            this._stateUpdatedAt = 0;
            return true;
        }
        const parsed = this._parseState(text);
        if (!parsed) return false; // Atomic writes make this rare; keep last good data.
        this._stateRaw = text;
        this._state = parsed;
        this._stateUpdatedAt = typeof parsed.updated_at === "number" ? parsed.updated_at : 0;
        return true;
    }

    _headerTimestamp() {
        const state = this._state;
        if (!state) return null;
        if (state.demo === true) {
            return typeof state.updated_at === "number" ? state.updated_at : null;
        }
        let latest = null;
        for (let i = 0; i < PROVIDER_ORDER.length; i++) {
            const provider = state.providers ? state.providers[PROVIDER_ORDER[i]] : null;
            if (!provider || typeof provider.last_success_at !== "number" || !isFinite(provider.last_success_at)) continue;
            if (latest === null || provider.last_success_at > latest) latest = provider.last_success_at;
        }
        return latest;
    }

    // ------------------------------------------------------------ polling

    _requestRefresh() {
        if (this._destroyed || this._refreshing) return;
        this._startPoll(true);
    }

    _startPoll(force) {
        if (this._destroyed || this._refreshing) return;
        const now = Date.now();
        if (now - this._lastPollAttempt < MIN_POLL_SPACING_MS) return;
        // Demo data stays on screen until the user explicitly refreshes.
        if (!force && this._state && this._state.demo === true) return;
        this._lastPollAttempt = now;

        if (!GLib.file_test(this._paths.pollerFile, GLib.FileTest.EXISTS)) {
            this._pollerMissing = true;
            this._lastPollError = null;
            this._render();
            return;
        }
        this._pollerMissing = false;

        let proc;
        try {
            proc = Gio.Subprocess.new(
                [this._paths.python, this._paths.pollerFile, "run"],
                Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE
            );
        } catch (e) {
            this._lastPollError = "无法启动采集器，请检查安装";
            global.logError("ai-quota: failed to start poller: " + (e && e.message ? e.message : e));
            this._render();
            return;
        }

        this._proc = proc;
        this._refreshing = true;
        this._refreshStartedAt = now;
        this._lastPollError = null;
        this._pendingResetRefresh = false;
        if (this._state) this._renderHeader(now);
        else this._render();

        proc.wait_check_async(null, (p, res) => {
            let success = false;
            try {
                success = p.wait_check_finish(res);
            } catch (e) {
                success = false;
            }
            if (this._destroyed || this._proc !== p) return;
            this._proc = null;
            this._refreshing = false;
            if (!success) {
                let code = -1;
                try {
                    code = p.get_exit_status();
                } catch (e) {
                    code = -1;
                }
                this._lastPollError = "采集器运行失败" + (code > 0 ? "（退出码 " + code + "）" : "");
                global.logWarning("ai-quota: poller failed, exit status " + code);
            }
            this._checkStateFile();
            this._render();
        });
    }

    _tick() {
        if (this._destroyed) return;
        const now = Date.now();

        if (this._checkStateFile()) this._render();

        let crossedReset = false;
        for (let i = 0; i < this._countdowns.length; i++) {
            const item = this._countdowns[i];
            const delta = item.resetsAt - now;
            const text = delta <= 0 ? item.expiredText : buildCountdownText(item.resetsAt, now);
            if (item.label.text !== text) item.label.set_text(text);
            if (item.wasFuture && delta <= 0) crossedReset = true;
            item.wasFuture = delta > 0;
        }
        if (crossedReset) {
            this._pendingResetRefresh = true;
            // Rebuild so windows whose reset time has passed show "已重置"
            // instead of yesterday's numbers until the refresh lands.
            this._render();
        }

        if (this._refreshing && now - this._refreshStartedAt > REFRESH_TIMEOUT_MS) {
            // Failsafe: never leave the card stuck on "刷新中…".
            this._refreshing = false;
            this._proc = null;
            this._lastPollError = "采集超时，请点刷新重试";
            this._render();
        }

        if (this._pendingResetRefresh && !this._refreshing &&
            now - this._lastPollAttempt >= RESET_REFRESH_DELAY_MS) {
            this._pendingResetRefresh = false;
            this._startPoll(false);
        }

        const intervalMs = Math.max(30, Number(this.refreshInterval) || 300) * 1000;
        const lastActivity = Math.max(this._stateUpdatedAt || 0, this._lastPollAttempt || 0);
        const demoMode = !!(this._state && this._state.demo === true);
        const freshAtLoad = this._lastPollAttempt === 0 && now - (this._stateUpdatedAt || 0) < FRESH_STATE_MS;
        if (!this._refreshing && !this._proc && !this._pollerMissing && !demoMode &&
            !freshAtLoad && now - lastActivity >= intervalMs) {
            this._startPoll(false);
        }

        this._renderHeader(now);
    }

    // ------------------------------------------------------------ rendering

    _renderHeader(nowMs) {
        if (!this._updatedLabel || this._destroyed) return;
        const now = typeof nowMs === "number" ? nowMs : Date.now();
        let text = "";
        if (this._refreshing) {
            text = "刷新中…";
        } else if (this.showUpdated) {
            const stamp = this._headerTimestamp();
            if (stamp !== null) text = "更新于 " + formatUpdated(stamp, now);
        }
        if (this._updatedLabel.text !== text) this._updatedLabel.set_text(text);

        const showDemo = !!(this._state && this._state.demo === true);
        if (this._demoBadge.visible !== showDemo) {
            if (showDemo) this._demoBadge.show();
            else this._demoBadge.hide();
        }
        const iconOpacity = this._refreshing ? 96 : 255;
        if (this._refreshIcon.get_opacity() !== iconOpacity) this._refreshIcon.set_opacity(iconOpacity);
        this._refreshButton.reactive = !this._refreshing;
    }

    _render() {
        if (!this._body || this._destroyed) return;
        clearContainer(this._body);
        this._countdowns = [];
        const now = Date.now();
        const state = this._state;

        if (!state) {
            this._renderEmpty();
            this._renderHeader(now);
            if (this.actor && typeof this.actor.queue_relayout === "function") this.actor.queue_relayout();
            return;
        }

        let rendered = 0;
        for (let i = 0; i < PROVIDER_ORDER.length; i++) {
            const id = PROVIDER_ORDER[i];
            const provider = state.providers ? state.providers[id] : null;
            if (!provider || typeof provider !== "object") continue;
            if (id === "opencode_go") this._addOpencodeGo(provider, now);
            else if (id === "deepseek") this._addDeepseek(provider, now);
            else continue;
            rendered++;
        }

        if (rendered === 0) {
            this._body.add_child(new St.Label({
                text: "状态文件里没有可显示的服务",
                style_class: "ai-quota-placeholder-hint",
            }));
        } else if (this._lastPollError) {
            this._body.add_child(new St.Label({
                text: this._lastPollError,
                style_class: "ai-quota-poller-error",
            }));
        }

        this._renderHeader(now);
        if (this.actor && typeof this.actor.queue_relayout === "function") this.actor.queue_relayout();
    }

    _renderEmpty() {
        const box = new St.BoxLayout({ vertical: true, style_class: "ai-quota-placeholder" });
        let title;
        let hint;
        if (this._pollerMissing) {
            title = "尚未安装采集器";
            hint = "请先运行 install.sh，再点右上角刷新";
        } else if (this._refreshing) {
            title = "正在获取用量…";
            hint = "首次采集通常只需要几秒";
        } else if (this._lastPollError) {
            title = "暂时没有数据";
            hint = this._lastPollError;
        } else {
            title = "等待首次采集…";
            hint = "采集器即将开始运行";
        }
        box.add_child(new St.Label({ text: title, style_class: "ai-quota-placeholder-title" }));
        box.add_child(new St.Label({ text: hint, style_class: "ai-quota-placeholder-hint" }));
        this._body.add_child(box);
    }

    // Clickable provider header.  Collapsed sections show a one-line summary
    // next to the chevron so several subscriptions still fit on screen.
    _addProviderHeader(section, providerId, title, badge, summary, collapsed) {
        const header = new St.BoxLayout({
            style_class: "ai-quota-section-header",
            reactive: true,
            track_hover: true,
            x_expand: true,
        });
        header.set_height(26); // keep every header the same height, whatever glyphs it contains
        header.add_child(new St.Label({
            text: title,
            style_class: "ai-quota-provider-name",
            y_align: Clutter.ActorAlign.CENTER,
        }));
        if (badge) {
            header.add_child(new St.Label({
                text: badge,
                style_class: "ai-quota-pill",
                y_align: Clutter.ActorAlign.CENTER,
            }));
        }
        const summaryClass = "ai-quota-summary" + (summary.severity ? " ai-quota-" + summary.severity : "");
        header.add_child(new St.Label({
            text: collapsed ? (summary.text || "") : "",
            style_class: summaryClass,
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        header.add_child(new St.Icon({
            icon_name: collapsed ? "pan-end-symbolic" : "pan-down-symbolic",
            icon_size: 12,
            style_class: "ai-quota-chevron",
            y_align: Clutter.ActorAlign.CENTER,
        }));
        // The desklet base class makes the whole card draggable: it grabs the
        // pointer on button-press, so a child would never receive the matching
        // button-release.  Toggle on press instead (and swallow the press so
        // the drag grab does not start).  Right-clicks bubble up to the menu.
        header.connect("button-press-event", (actor, event) => {
            if (event.get_button() !== 1) return false;
            GLib.idle_add(GLib.PRIORITY_DEFAULT_IDLE, () => {
                if (!this._destroyed) this._toggleCollapsed(providerId);
                return GLib.SOURCE_REMOVE;
            });
            return true;
        });
        section.add_child(header);
    }

    // Headline shown while a provider section is collapsed.
    _summarizeOpencode(provider, now) {
        const windows = Array.isArray(provider.windows) ? provider.windows : [];
        const usable = (provider.status === "ok" || provider.status === "stale") && windows.length > 0;
        if (!usable) return { text: "无数据", severity: "warn" };

        let minimumRemaining = null;
        let maximumUsed = null;
        let active = 0;
        for (let i = 0; i < windows.length; i++) {
            const window = windows[i];
            if (!window || typeof window !== "object") continue;
            const resetsAt = typeof window.resets_at === "number" && isFinite(window.resets_at)
                ? window.resets_at
                : null;
            if (resetsAt !== null && resetsAt <= now) continue; // already reset, waiting for refresh
            active++;
            const status = typeof window.status === "string" ? window.status.toLowerCase() : "ok";
            const ok = status === "ok";
            const remaining = ok ? clampPercent(window.remaining_percent) : 0;
            const used = ok ? clampPercent(window.used_percent) : 100;
            if (minimumRemaining === null || remaining < minimumRemaining) minimumRemaining = remaining;
            if (maximumUsed === null || used > maximumUsed) maximumUsed = used;
        }

        let text;
        let severity;
        if (active === 0) {
            text = "已重置";
            severity = "muted";
        } else {
            // Colour always reflects the remaining headroom, even in "used" mode.
            severity = severityFor(minimumRemaining);
            text = this.displayMode === "used"
                ? "最高 " + formatPercent(maximumUsed)
                : "最低 " + formatPercent(minimumRemaining);
        }
        if (provider.status === "stale") text = "⚠ " + text;
        return { text: text, severity: severity };
    }

    _summarizeDeepseek(provider) {
        const usable = provider.status === "ok" || provider.status === "stale";
        if (!usable) return { text: "无数据", severity: "warn" };

        const balances = Array.isArray(provider.balances) ? provider.balances : [];
        let text;
        let severity = null;
        if (provider.is_available === false) {
            text = "不可用";
            severity = "bad";
        } else if (balances.length === 0) {
            text = "无余额";
            severity = "muted";
        } else {
            const parts = [];
            for (let i = 0; i < balances.length && i < 2; i++) {
                const balance = balances[i];
                if (!balance || typeof balance !== "object") continue;
                parts.push(formatMoney(balance.currency, balance.total));
            }
            text = parts.length > 0 ? parts.join(" · ") : "无余额";
        }
        if (provider.status === "stale") text = "⚠ " + text;
        return { text: text, severity: severity };
    }

    _addErrorBlock(section, errorText, errorCode) {
        const box = new St.BoxLayout({ vertical: true, style_class: "ai-quota-error-block" });
        box.add_child(new St.Label({
            text: errorText || "暂无数据",
            style_class: "ai-quota-error-title",
        }));
        box.add_child(new St.Label({
            text: ERROR_HINTS[errorCode] || "请稍后点刷新重试",
            style_class: "ai-quota-error-hint",
        }));
        section.add_child(box);
    }

    _addStaleLines(section, provider) {
        const now = Date.now();
        const box = new St.BoxLayout({ vertical: true, style_class: "ai-quota-stale" });
        box.add_child(new St.Label({
            text: "刷新失败：" + (provider.error || "未知错误"),
            style_class: "ai-quota-stale-line",
        }));
        const stamp = provider.last_success_at;
        let when = "";
        if (typeof stamp === "number" && isFinite(stamp)) {
            when = isSameDay(stamp, now) ? formatClock(stamp) : formatUpdated(stamp, now);
        }
        box.add_child(new St.Label({
            text: when ? "仍显示 " + when + " 的数据" : "仍显示上一次成功获取的数据",
            style_class: "ai-quota-stale-sub",
        }));
        section.add_child(box);
    }

    _addOpencodeGo(provider, now) {
        const collapsed = this._collapsed["opencode_go"] === true;
        const section = new St.BoxLayout({
            vertical: true,
            style_class: collapsed ? "ai-quota-section ai-quota-section-collapsed" : "ai-quota-section",
        });
        this._addProviderHeader(section, "opencode_go", "OpenCode Go", provider.plan || "Go",
            this._summarizeOpencode(provider, now), collapsed);
        if (collapsed) {
            this._body.add_child(section);
            return;
        }

        const windows = Array.isArray(provider.windows) ? provider.windows : [];
        const usable = provider.status === "ok" || provider.status === "stale";
        if (!usable || windows.length === 0) {
            this._addErrorBlock(section, provider.error || "暂无用量数据", provider.error_code);
            this._body.add_child(section);
            return;
        }

        const stale = provider.status !== "ok";
        const list = new St.BoxLayout({ vertical: true, style_class: "ai-quota-windows" });
        if (stale) list.set_opacity(140);
        for (let i = 0; i < windows.length; i++) {
            const window = windows[i];
            if (!window || typeof window !== "object") continue;
            list.add_child(this._buildWindowBlock(window, now));
        }
        section.add_child(list);
        if (stale) this._addStaleLines(section, provider);
        this._body.add_child(section);
    }

    _buildWindowBlock(window, now) {
        const block = new St.BoxLayout({ vertical: true, style_class: "ai-quota-window" });
        const label = WINDOW_LABELS[window.id] || window.label || String(window.id || "窗口");

        const resetsAt = typeof window.resets_at === "number" && isFinite(window.resets_at)
            ? window.resets_at
            : null;
        const expired = resetsAt !== null && resetsAt <= now;
        const status = typeof window.status === "string" ? window.status.toLowerCase() : "ok";
        const exhausted = status !== "ok";
        const remaining = clampPercent(window.remaining_percent);
        const used = clampPercent(window.used_percent);

        let valueText;
        let severity;
        if (expired) {
            valueText = "已重置";
            severity = "muted";
        } else if (exhausted) {
            valueText = "已用尽";
            severity = "bad";
        } else if (this.displayMode === "used") {
            valueText = "已用 " + formatPercent(used);
            severity = severityFor(remaining);
        } else {
            valueText = "剩余 " + formatPercent(remaining);
            severity = severityFor(remaining);
        }

        const top = new St.BoxLayout({ style_class: "ai-quota-window-top" });
        top.add_child(new St.Label({
            text: label,
            style_class: "ai-quota-window-label",
            y_align: Clutter.ActorAlign.CENTER,
        }));
        top.add_child(new St.Label({
            text: valueText,
            style_class: "ai-quota-window-value ai-quota-" + severity,
            x_expand: true,
            x_align: Clutter.ActorAlign.END,
            y_align: Clutter.ActorAlign.CENTER,
        }));
        block.add_child(top);

        let fraction;
        if (expired || exhausted) fraction = 0;
        else if (this.displayMode === "used") fraction = used / 100;
        else fraction = remaining / 100;
        block.add_child(createBar(fraction, SEVERITY_COLORS[severity] || SEVERITY_COLORS.muted));

        const expiredText = "已重置，等待刷新";
        if (resetsAt === null) {
            block.add_child(new St.Label({
                text: "重置时间未知",
                style_class: "ai-quota-window-reset",
            }));
        } else {
            const text = resetsAt <= now ? expiredText : buildCountdownText(resetsAt, now);
            const resetLabel = new St.Label({
                text: text,
                style_class: "ai-quota-window-reset",
            });
            this._countdowns.push({
                label: resetLabel,
                resetsAt: resetsAt,
                wasFuture: resetsAt > now,
                expiredText: expiredText,
            });
            block.add_child(resetLabel);
        }
        return block;
    }

    _addDeepseek(provider, now) {
        const collapsed = this._collapsed["deepseek"] === true;
        const section = new St.BoxLayout({
            vertical: true,
            style_class: collapsed ? "ai-quota-section ai-quota-section-collapsed" : "ai-quota-section",
        });
        this._addProviderHeader(section, "deepseek", "DeepSeek", null,
            this._summarizeDeepseek(provider), collapsed);
        if (collapsed) {
            this._body.add_child(section);
            return;
        }

        const usable = provider.status === "ok" || provider.status === "stale";
        if (!usable) {
            this._addErrorBlock(section, provider.error || "暂无余额数据", provider.error_code);
            this._body.add_child(section);
            return;
        }

        const stale = provider.status !== "ok";
        const balances = Array.isArray(provider.balances) ? provider.balances : [];
        const list = new St.BoxLayout({ vertical: true, style_class: "ai-quota-balance-list" });
        if (stale) list.set_opacity(140);

        if (balances.length === 0) {
            list.add_child(new St.Label({ text: "接口未返回余额", style_class: "ai-quota-muted" }));
        }
        for (let i = 0; i < balances.length; i++) {
            const balance = balances[i];
            if (!balance || typeof balance !== "object") continue;
            const row = new St.BoxLayout({ style_class: "ai-quota-balance-row" });
            row.add_child(new St.Label({
                text: formatMoney(balance.currency, balance.total),
                style_class: "ai-quota-balance-total",
                y_align: Clutter.ActorAlign.CENTER,
            }));
            const parts = [];
            if (balance.topped_up !== null && balance.topped_up !== undefined) {
                parts.push("充值 " + formatMoney(balance.currency, balance.topped_up));
            }
            if (balance.granted !== null && balance.granted !== undefined) {
                parts.push("赠金 " + formatMoney(balance.currency, balance.granted));
            }
            if (parts.length > 0) {
                row.add_child(new St.Label({
                    text: parts.join(" · "),
                    style_class: "ai-quota-balance-detail",
                    x_expand: true,
                    x_align: Clutter.ActorAlign.END,
                    y_align: Clutter.ActorAlign.CENTER,
                }));
            }
            list.add_child(row);
        }

        if (provider.is_available === false) {
            list.add_child(new St.Label({ text: "账户当前不可用", style_class: "ai-quota-balance-note" }));
        }

        section.add_child(list);
        if (stale) this._addStaleLines(section, provider);
        this._body.add_child(section);
    }
}

function main(metadata, desklet_id) {
    return new AiQuotaDesklet(metadata, desklet_id);
}
