#!/usr/bin/env python3
"""DualSense Control: GTK4/libadwaita front-end for the tools in this folder.

Status, audio routing, haptics/audio streaming settings, lightbar/LEDs/triggers, power saving and service
control. Runs in the background with a tray icon (StatusNotifierItem: KDE natively, GNOME via the
AppIndicator extension) and raises notifications for connect/disconnect and low battery.

  python3 ds_gui.py            open the window
  python3 ds_gui.py --hidden   start in the tray (used by autostart)
  python3 ds_gui.py --shots DIR  render each page to DIR/<page>.png and exit (testing)
"""
import argparse, copy, json, os, subprocess, sys, threading, time

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk
from .paths import launcher, runtime_dir
from . import ds_power as DP
from . import pair as PAIR
from . import firmware as FW

APP_ID = "local.dualsense.Control"
CONF_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "dualsense-linux-tools")
CONF = os.path.join(CONF_DIR, "config.json")
RUNTIME = runtime_dir()
DEFAULTS = {"dim_after": 60, "off_after": 600, "haptics_max": 25, "haptics_gain": 3.0, "direct_max": 50,
            "amp": 0.9, "headphone": False, "route_auto": True, "speaker_gain": 2, "rumble_attenuation": 0, "trigger_attenuation": 0, "led_brightness": 0, "prefer_usb": True, "auto_pair_usb": False, "speaker_volume": 255,
            "mic_muted_default": True}
EFFECTS = [
    ("Off", "off", []),
    ("Resistance", "feedback", [("Start position", 0, 9, 5), ("Strength", 0, 8, 5)]),
    ("Weapon click", "weapon", [("Start", 2, 7, 3), ("Stop", 3, 8, 6), ("Strength", 0, 8, 6)]),
    ("Vibration", "vibration", [("Position", 0, 9, 5), ("Amplitude", 0, 8, 5), ("Frequency (Hz)", 1, 255, 30)]),
]


# ------------------------------------------------------------------ helpers
_conf_base = {}                                            # the settings as last loaded or saved: what differs was changed here


def read_conf_file():
    """The config file's settings; {} when there is none, ValueError when it is not a JSON object."""
    try:
        with open(CONF) as f:
            c = json.load(f)
    except OSError:
        return {}
    if not isinstance(c, dict):
        raise ValueError("not a JSON object")
    return c


def load_conf():
    global _conf_base
    c = copy.deepcopy(DEFAULTS)
    try:
        c.update(read_conf_file())
    except ValueError:
        pass
    _conf_base = copy.deepcopy(c)
    return c


def merge_changes(disk, base, new):
    """`disk` with only what changed from `base` to `new` applied, per pad for the settings kept per pad."""
    out = dict(disk)
    for k in base.keys() | new.keys():
        if k not in new:
            out.pop(k, None)
        elif k in base and new[k] == base[k]:
            continue
        elif isinstance(new[k], dict):
            out[k] = merge_changes(*(x.get(k) if isinstance(x.get(k), dict) else {} for x in (out, base)), new[k])
        else:
            out[k] = new[k]
    return out


def save_conf(c):
    """Write the settings changed in the app; the file may have been edited by hand since it was loaded. Written to a
    temporary file first, so a service reading it at that moment never sees half a file."""
    global _conf_base
    os.makedirs(CONF_DIR, exist_ok=True)
    path = os.path.realpath(CONF)                          # keep a symlink (dotfiles) a symlink
    try:
        out = merge_changes(read_conf_file(), _conf_base, c)
    except ValueError:                                     # a typo in a hand edit: keep that file, save what the app knows
        os.replace(path, path + ".bad")
        out = c
    with open(path + ".tmp", "w") as f:
        json.dump(out, f, indent=1)
    os.replace(path + ".tmp", path)
    _conf_base = copy.deepcopy(c)


def run_bg(*cmd, then=None):
    def work():
        r = subprocess.run(cmd, capture_output=True, text=True)
        if cmd[0] == "dualsensectl":                     # using the controller counts as activity for ds_power
            try:
                p = os.path.join(RUNTIME, "ds-busy")
                open(p, "a").close()
                os.utime(p)
            except OSError:
                pass
        if os.environ.get("DS_GUI_DEBUG"):
            print("CMD", " ".join(cmd), "-> rc", r.returncode, r.stderr.strip()[-80:], flush=True)
        if then:
            GLib.idle_add(then, r)
    threading.Thread(target=work, daemon=True).start()


def ctl(*args, mac=None, then=None):
    run_bg("dualsensectl", *(["-d", mac] if mac else []), *args, then=then)


def read_battery(mac):
    """(capacity %, status) of a pad, or (None, None)."""
    d = "/sys/class/power_supply/ps-controller-battery-" + mac
    try:
        return int(open(d + "/capacity").read()), open(d + "/status").read().strip()
    except (OSError, ValueError):
        return None, None


def battery_alerts(bats, warned, low=15):
    """Pads to warn about now and the new set of already-warned pads. bats: {mac: (capacity %, status)}.
    A pad is warned once while it discharges at or below `low`; charging (or going away) re-arms the warning."""
    warned, now = set(warned) & set(bats), []
    for m, (cap, status) in bats.items():
        if cap is not None and cap <= low and status == "Discharging":
            if m not in warned:
                warned.add(m)
                now.append((m, cap))
        elif status == "Charging":
            warned.discard(m)
    return now, warned


_hosts_cache = {}                                   # pad mac -> (time read, [host macs]); filled only while the pad is on a cable
_adapter = [None]


def adapter_address():
    if _adapter[0] is None:
        out = subprocess.run(["bluetoothctl", "list"], capture_output=True, text=True).stdout
        _adapter[0] = next((ln.split()[1].upper() for ln in out.splitlines() if ln.startswith("Controller")), "")
    return _adapter[0]


def read_hosts(mac, usb):
    """The pad's host slots (PS + △/○/✕/□, see pair.parse_slots). Read over the cable at most every 20 s; over
    Bluetooth the last value read is shown. Returns (slots, read_now) or (None, False) if never read."""
    now = time.monotonic()
    t, hosts = _hosts_cache.get(mac, (0.0, None))
    if usb and now - t > 20:
        d = DP.usb_pads().get(mac)
        node = DP.usb_hidraw_of(d) if d else None
        if node:
            try:
                fd = os.open(node, os.O_RDWR)
                try:
                    hosts = PAIR.host_slots(fd)
                finally:
                    os.close(fd)
                _hosts_cache[mac] = (now, hosts)
            except OSError:
                pass
    return hosts, usb and hosts is not None


def describe_hosts(hosts, adapter, names=None, slots=None):
    """(text, pc_first): one line for the Status page. `names` maps addresses to names the user chose (config host_names).
    With `slots` (pair.parse_slots) the line lists the PS + button slots instead of the bare order."""
    names = {k.upper(): v for k, v in (names or {}).items()}

    def label(m):
        return "this PC" if m == adapter else names.get(m, m)
    if not hosts:
        return "Unknown: plug the pad in with a cable to read it", None
    if slots:
        text = PAIR.describe_slots(slots, adapter, names)
        keys = PAIR.slots_of(slots, adapter)
        if not keys:
            return text + " (this PC is not paired)", False
        if hosts[0] == adapter:
            return text + f". PS + {keys[0]} (pad off) connects here", True
        return text + f". A plain PS press goes to {label(hosts[0])}; PS + {keys[0]} (pad off) connects here", False
    text = "  >  ".join(f"{i + 1}. {label(m)}" for i, m in enumerate(hosts))
    if adapter not in hosts:
        return text + " (this PC is not paired)", False
    if hosts[0] == adapter:
        return text, True
    return text + f" (a PS button press goes to {label(hosts[0])} first)", False


def read_state(mac, pads):
    """Cheap snapshot of the selected pad and the services (runs in a worker thread)."""
    bt, usb = mac in DP.bt_pads(), bool(mac) and mac in DP.usb_pads()
    st = {"connected": bool(pads), "pads": pads, "mac": mac, "bt": bt, "usb": usb, "battery": None, "charging": None,
          "batteries": {m: read_battery(m) for m in pads}, "power": False, "stream": False, "muted": False,
          "hosts": None, "adapter": adapter_address()}
    if mac:
        st["slots"], _ = read_hosts(mac, usb)
        st["hosts"] = PAIR.order_of(st["slots"]) if st["slots"] else None
    if mac:
        st["battery"], st["charging"] = st["batteries"].get(mac, (None, None))
    for key, unit in (("power", "ds-power"), ("stream", "ds-stream")):
        st[key] = subprocess.run(["systemctl", "--user", "is-active", unit + ".service"],
                                 capture_output=True, text=True).stdout.strip() == "active"
    try:
        with open(DP.mute_state_file(mac)) as f:
            st["muted"] = f.read().strip() == "1"
    except OSError:
        pass
    return st


def firmware(mac):
    r = subprocess.run(["dualsensectl", "-d", mac, "info"], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        if line.startswith("Firmware"):
            return line.split(":", 1)[1].strip()
    return "unknown"


# ------------------------------------------------------------------ tray (StatusNotifierItem)
SNI_XML = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/><property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/><property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/><property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
<property name="Menu" type="o" access="read"/><property name="ItemIsMenu" type="b" access="read"/>
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewToolTip"/><signal name="NewStatus"><arg type="s"/></signal>
</interface></node>"""


MENU_XML = """<node><interface name="com.canonical.dbusmenu">
<method name="GetLayout"><arg type="i" name="parentId" direction="in"/><arg type="i" name="recursionDepth" direction="in"/>
<arg type="as" name="propertyNames" direction="in"/><arg type="u" name="revision" direction="out"/>
<arg type="(ia{sv}av)" name="layout" direction="out"/></method>
<method name="GetGroupProperties"><arg type="ai" name="ids" direction="in"/><arg type="as" name="propertyNames" direction="in"/>
<arg type="a(ia{sv})" name="properties" direction="out"/></method>
<method name="Event"><arg type="i" name="id" direction="in"/><arg type="s" name="eventId" direction="in"/>
<arg type="v" name="data" direction="in"/><arg type="u" name="timestamp" direction="in"/></method>
<method name="AboutToShow"><arg type="i" name="id" direction="in"/><arg type="b" name="needUpdate" direction="out"/></method>
<property name="Version" type="u" access="read"/><property name="TextDirection" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<signal name="LayoutUpdated"><arg type="u" name="revision"/><arg type="i" name="parent"/></signal>
</interface></node>"""


class Tray:
    def __init__(self, on_activate, on_quit=None):
        self.on_activate, self.on_quit, self.ok = on_activate, on_quit, False
        self.revision = 1
        self.icon, self.tip, self.status = "input-gaming-symbolic", "DualSense", "Passive"
        try:
            self.conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            info = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
            self.conn.register_object("/StatusNotifierItem", info.interfaces[0], self._call, self._get, None)
            minfo = Gio.DBusNodeInfo.new_for_xml(MENU_XML)
            self.conn.register_object("/MenuBar", minfo.interfaces[0], self._menu_call, self._menu_get, None)
            self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
            Gio.bus_own_name_on_connection(self.conn, self.name, Gio.BusNameOwnerFlags.NONE, None, None)
            self.conn.call("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher", "org.kde.StatusNotifierWatcher",
                           "RegisterStatusNotifierItem", GLib.Variant("(s)", (self.name,)), None,
                           Gio.DBusCallFlags.NONE, 2000, None, self._registered)
        except GLib.Error as e:
            print("tray unavailable:", e.message)

    def _registered(self, conn, res):
        try:
            conn.call_finish(res)
            self.ok = True
        except GLib.Error as e:
            print("no tray watcher:", e.message)

    def _call(self, conn, sender, path, iface, method, params, inv):
        if method in ("Activate", "SecondaryActivate", "ContextMenu"):
            GLib.idle_add(self.on_activate)
        inv.return_value(None)

    def _get(self, conn, sender, path, iface, prop):
        return {"Category": GLib.Variant("s", "Hardware"), "Id": GLib.Variant("s", "dualsense-control"),
                "Title": GLib.Variant("s", "DualSense"), "Status": GLib.Variant("s", self.status),
                "IconName": GLib.Variant("s", self.icon), "Menu": GLib.Variant("o", "/MenuBar"), "IconThemePath": GLib.Variant("s", ""),
                "ItemIsMenu": GLib.Variant("b", False),
                "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], "DualSense", self.tip))}.get(prop)

    def _items(self):
        def item(i, label, enabled=True, sep=False):
            props = {"type": GLib.Variant("s", "separator")} if sep else {
                "label": GLib.Variant("s", label), "enabled": GLib.Variant("b", enabled)}
            return GLib.Variant("(ia{sv}av)", (i, props, []))
        return [item(1, "Open DualSense Control"), item(2, self.tip, enabled=False), item(3, "", sep=True),
                item(4, "Quit")]

    def _menu_call(self, conn, sender, path, iface, method, params, inv):
        if method == "GetLayout":
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, self._items())
            inv.return_value(GLib.Variant("(u(ia{sv}av))", (self.revision, root)))
        elif method == "GetGroupProperties":
            inv.return_value(GLib.Variant("(a(ia{sv}))", ([],)))
        elif method == "AboutToShow":
            inv.return_value(GLib.Variant("(b)", (True,)))
        elif method == "Event":
            ident, event = params.unpack()[0], params.unpack()[1]
            if event == "clicked":
                GLib.idle_add(self.on_activate if ident == 1 else (self.on_quit or (lambda: None)))
            inv.return_value(None)
        else:
            inv.return_value(None)

    def _menu_get(self, conn, sender, path, iface, prop):
        return {"Version": GLib.Variant("u", 3), "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal")}.get(prop)

    def update(self, icon, tip, status):
        changed = (icon, tip, status) != (self.icon, self.tip, self.status)
        self.icon, self.tip, self.status = icon, tip, status
        if changed and self.ok:
            self.revision += 1
            self.conn.emit_signal(None, "/MenuBar", "com.canonical.dbusmenu", "LayoutUpdated",
                                  GLib.Variant("(ui)", (self.revision, 0)))
        if changed and self.ok:
            for sig in ("NewIcon", "NewToolTip"):
                self.conn.emit_signal(None, "/StatusNotifierItem", "org.kde.StatusNotifierItem", sig, None)
            self.conn.emit_signal(None, "/StatusNotifierItem", "org.kde.StatusNotifierItem", "NewStatus",
                                  GLib.Variant("(s)", (status,)))


# ------------------------------------------------------------------ window
class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title="DualSense Control", default_width=900, default_height=760)
        self.app, self.conf, self._busy = app, load_conf(), False
        self._fw_verdict = {}                                # pad -> result of the last "Check for update"
        self.toasts = Adw.ToastOverlay()
        stack = Adw.ViewStack()
        self.pages = {}
        for name, title, icon, build in (("status", "Status", "input-gaming-symbolic", self.page_status),
                                         ("audio", "Audio", "audio-speakers-symbolic", self.page_audio),
                                         ("controls", "Controls", "preferences-other-symbolic", self.page_controls),
                                         ("power", "Power", "battery-symbolic", self.page_power)):
            page = build()
            stack.add_titled_with_icon(page, name, title, icon)
            self.pages[name] = page
        self.stack = stack
        switcher = Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE)
        header = Adw.HeaderBar(title_widget=switcher)
        self.pad_macs = []
        self.pad_drop = Gtk.DropDown(model=Gtk.StringList.new([]), visible=False, tooltip_text="Controller to configure")
        self.pad_drop.connect("notify::selected", self.on_pad_selected)
        header.pack_start(self.pad_drop)
        menu = Gio.Menu()
        menu.append("Quit", "app.quit")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))
        bar = Adw.ViewSwitcherBar(stack=stack)
        self.bar = bar
        view = Adw.ToolbarView(content=stack)
        view.add_top_bar(header)
        view.add_bottom_bar(bar)
        self.toasts.set_child(view)
        self.set_content(self.toasts)
        # The header (pad dropdown, the four tab labels, menu, window buttons) needs ~880 px; narrower than that the tab
        # labels were cut, so below it the tabs move to a bar at the bottom instead.
        cond = Adw.BreakpointCondition.parse("max-width: 880sp")
        bp = Adw.Breakpoint.new(cond)
        bp.add_setter(bar, "reveal", True)
        bp.add_setter(switcher, "visible", False)
        self.add_breakpoint(bp)
        self.connect("close-request", self.on_close)

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=text, timeout=2))

    def ctl(self, *args, then=None):
        """dualsensectl on the pad chosen in the header."""
        if not self.app.sel:
            self.toast("No controller connected")
            return
        ctl(*args, mac=self.app.sel, then=then)

    def ctl_all(self, *args, then=None):
        """dualsensectl on every connected pad (settings that are shared by all pads)."""
        for mac in self.app.pads:
            ctl(*args, mac=mac, then=then)

    def update_name_rows(self, slots, adapter):
        """One entry per other host in the pad's slots, to name it (config host_names); rebuilt only when the hosts change."""
        hosts = []
        for e in slots or []:
            if e and e[1] != adapter and e[1] not in hosts:
                hosts.append(e[1])
        if hosts == list(self._name_rows):
            return
        for row in self._name_rows.values():
            self.r_hosts.remove(row)
        self._name_rows = {}
        names = {k.upper(): v for k, v in (self.conf.get("host_names") or {}).items()}
        for m in hosts:
            row = Adw.EntryRow(title=f"Name for {m}", text=names.get(m, ""), show_apply_button=True)
            row.connect("apply", self.on_host_name, m)
            self.r_hosts.add_row(row)
            self._name_rows[m] = row

    def on_host_name(self, row, mac):
        names = {k.upper(): v for k, v in (self.conf.get("host_names") or {}).items()}
        name = row.get_text().strip()
        if name:
            names[mac] = name
        else:
            names.pop(mac, None)
        self.conf["host_names"] = names
        save_conf(self.conf)
        self.toast(f"{mac} is now called {name}" if name else f"Name for {mac} removed")

    def on_fw_check(self, *_):
        """Read the pad's firmware report (0x20) and compare it with Sony's list; the list has to come from Sony's server."""
        mac = self.app.sel
        if not mac:
            self.toast("No controller connected")
            return
        self.fw_check.set_sensitive(False)
        self.toast("Fetching the latest versions from Sony's update server…")

        def work():
            try:
                node = FW.pads().get(mac)
                info = FW.read_info(node) if node else None
            except Exception:                                # the button must come back whatever goes wrong
                info = None
            try:
                latest = FW.fetch_latest()
            except Exception:
                latest = None
            GLib.idle_add(done, info, latest)

        def done(info, latest):
            self.fw_check.set_sensitive(True)
            if info is None:
                self.toast("Could not read the controller's firmware info")
            elif latest is None:
                self.toast("Could not reach Sony's update server")
            else:
                self._fw_verdict[mac] = f"Update version 0x{info['update']:04X}: {FW.verdict(info, latest)}"
                if mac == self.app.sel:                      # the user may have picked another pad meanwhile
                    self.r_fw.set_subtitle(f"{self.app.fw.get(mac) or '–'}\n{self._fw_verdict[mac]}")
                    self.r_fw.set_subtitle_lines(0)
            return False
        threading.Thread(target=work, daemon=True).start()

    def on_pad_selected(self, drop, _):
        i = drop.get_selected()
        if self._busy or i >= len(self.pad_macs) or self.pad_macs[i] == self.app.sel:
            return
        self.app.sel = self.pad_macs[i]
        self.load_lightbar()
        self.app.poll()

    def load_lightbar(self):
        """Show the lightbar and player LED choices saved for the selected pad."""
        lb = (self.conf.get("lightbars") or {}).get(self.app.sel or "") or self.conf.get("lightbar") or [0, 80, 255, 255]
        busy, self._busy = self._busy, True
        c = Gdk.RGBA()
        c.red, c.green, c.blue, c.alpha = lb[0] / 255, lb[1] / 255, lb[2] / 255, 1
        self.color.set_rgba(c)
        self.light_br.set_value(lb[3])
        self.sw_light.set_active(self.app.sel not in (self.conf.get("lightbars_off") or []))
        self.player.set_selected(DP.player_leds(self.app.sel) if self.app.sel else 0)
        self._busy = busy

    def on_close(self, *_):
        if self.app.tray.ok:
            self.set_visible(False)
            return True
        self.app.quit()                                    # no tray to come back from
        return False

    # ---- status
    def page_status(self):
        p = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Controller")
        self.r_conn = Adw.ActionRow(title="Connection", subtitle="Checking…")
        self.r_batt = Adw.ActionRow(title="Battery")
        self.bar_batt = Gtk.LevelBar(min_value=0, max_value=100, value=0, valign=Gtk.Align.CENTER, width_request=140)
        self.r_batt.add_suffix(self.bar_batt)
        self.r_fw = Adw.ActionRow(title="Firmware", subtitle="–")
        self.fw_check = Gtk.Button(label="Check for update", valign=Gtk.Align.CENTER,
                                   tooltip_text="Asks Sony's update server (fwupdater.dl.playstation.net) for the latest version "
                                                "list. Nothing about you or the controller is sent, and nothing is written to the controller")
        self.fw_check.connect("clicked", self.on_fw_check)
        self.r_fw.add_suffix(self.fw_check)
        self.r_mute = Adw.ActionRow(title="Mic mute (mute button)", subtitle="–")
        self.r_hosts = Adw.ExpanderRow(title="Bluetooth hosts", subtitle="–",
                                     tooltip_text="The pad's four host slots. With the pad off, PS + △/○/✕/□ connects to that slot's "
                                                  "device; a plain PS press goes to the one used last")
        if hasattr(self.r_hosts, "set_subtitle_lines"):                # libadwaita 1.3+
            self.r_hosts.set_subtitle_lines(0)
        self._name_rows = {}                                  # host address -> its "Name for …" entry inside r_hosts
        for r in (self.r_conn, self.r_batt, self.r_fw, self.r_mute, self.r_hosts):
            g.add(r)
        p.add(g)
        g2 = Adw.PreferencesGroup(title="Background services")
        self.s_power = Adw.ActionRow(title="Power saving", subtitle="ds-power.service")
        self.s_stream = Adw.ActionRow(title="Audio streaming", subtitle="ds-stream.service")
        g2.add(self.s_power)
        g2.add(self.s_stream)
        p.add(g2)
        g3 = Adw.PreferencesGroup()
        off = Gtk.Button(label="Power off controller", css_classes=["destructive-action"], halign=Gtk.Align.START, margin_top=12)
        off.connect("clicked", lambda *_: self.ctl("power-off", then=lambda r: self.toast("Power-off sent")))
        g3.add(off)
        p.add(g3)
        return p

    # ---- audio
    def page_audio(self):
        p = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Output on the controller")
        self.route = Adw.ComboRow(title="Route", subtitle="Automatic follows the headphone jack, like a PS5; a plugged-in headset mutes the internal speaker",
                                  model=Gtk.StringList.new(["Automatic", "Internal speaker", "Headphone jack"]))
        self.route.set_selected(0 if self.conf.get("route_auto", True) else 2 if self.conf["headphone"] else 1)
        self.route.connect("notify::selected", self.on_route)
        g.add(self.route)
        vol = Adw.ActionRow(title="Volume", subtitle="Saved, and re-sent whenever the controller connects. The built-in speaker is quiet; 255 is a good start")
        self.vol = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 255, 5)
        self.vol.set_value(self.conf.get("speaker_volume", 255))
        self.vol.set_hexpand(True)
        self.vol.set_size_request(220, -1)
        self.vol.set_valign(Gtk.Align.CENTER)
        self._vol_timer = None
        self.vol.connect("value-changed", self.on_volume)
        vol.add_suffix(self.vol)
        g.add(vol)
        self.preamp = Adw.SpinRow(title="Speaker preamp (in the controller, 0-7)",
                                  subtitle="2 is what Linux uses on USB; over Bluetooth nothing set it before, so the speaker was quiet",
                                  adjustment=Gtk.Adjustment(value=self.conf.get("speaker_gain", 2), lower=0, upper=7, step_increment=1))
        self.preamp.connect("notify::value", self.on_preamp)
        g.add(self.preamp)
        test = Gtk.Button(label="Play test tone", valign=Gtk.Align.CENTER)
        test.connect("clicked", self.on_test_tone)
        row = Adw.ActionRow(title="Test", subtitle="Plays a 1 second tone to the DualSense output (Bluetooth or USB)")
        row.add_suffix(test)
        g.add(row)
        p.add(g)

        g2 = Adw.PreferencesGroup(title="Use it from apps",
                                  description="Pick “DualSense &lt;address&gt;” (speaker + derived haptics) or "
                                              "“DualSense &lt;address&gt; haptics 4ch” (channels 3/4 drive the "
                                              "haptic motors directly) as the output device.")
        sound = Gtk.Button(label="Open sound settings", valign=Gtk.Align.CENTER)
        sound.connect("clicked", self.open_sound_settings)
        r = Adw.ActionRow(title="Sound settings")
        r.add_suffix(sound)
        g2.add(r)
        p.add(g2)

        g3 = Adw.PreferencesGroup(title="Streaming levels", description="Applied by restarting the streaming service.")
        self.spin = {}
        for key, title, lo, hi, step, digits in (("amp", "Speaker gain (above 1 may distort)", 0.1, 2.0, 0.05, 2),
                                                 ("haptics_max", "Derived haptics strength", 1, 127, 1, 0),
                                                 ("haptics_gain", "Derived haptics gain", 0.5, 12, 0.5, 1),
                                                 ("direct_max", "Direct haptics strength (ch 3/4)", 1, 127, 1, 0)):
            row = Adw.SpinRow(title=title, digits=digits,
                              adjustment=Gtk.Adjustment(value=self.conf[key], lower=lo, upper=hi, step_increment=step))
            self.spin[key] = row
            g3.add(row)
        apply = Gtk.Button(label="Apply", css_classes=["suggested-action"], halign=Gtk.Align.START, margin_top=12)
        apply.connect("clicked", self.on_apply_stream)
        g3.add(apply)
        p.add(g3)
        return p

    def on_route(self, row, _):
        if self._busy:
            return
        auto, hp = row.get_selected() == 0, row.get_selected() == 2
        self.conf["route_auto"] = auto
        if not auto:
            self.conf["headphone"] = hp
            self.ctl_all("speaker", "headphone" if hp else "internal")
        save_conf(self.conf)
        run_bg("systemctl", "--user", "restart", "ds-stream.service",
               then=lambda r: self.toast("Route follows the jack" if auto else "Routed to " + ("headphones" if hp else "speaker")))

    def on_volume(self, scale):
        if self._vol_timer:
            GLib.source_remove(self._vol_timer)
        self._vol_timer = GLib.timeout_add(300, self._send_volume, int(scale.get_value()))

    def _send_volume(self, v):
        self._vol_timer = None
        self.conf["speaker_volume"] = v
        save_conf(self.conf)
        self.ctl_all("volume", str(v))
        return False

    def on_preamp(self, row, _):
        if self._busy:
            return
        g = int(row.get_value())
        self.conf["speaker_gain"] = g
        save_conf(self.conf)
        sent = [m for m in self.app.pads if DP.send_speaker_gain(m, g)]
        self.toast(f"Speaker preamp {g}" + ("" if sent else " saved (no controller connected)"))

    def on_test_tone(self, *_):
        """Play a 1 s tone to the virtual output, so it exercises the same path apps use (Bluetooth or USB)."""
        import wave, struct, math
        path = os.path.join(RUNTIME, "ds-test-tone.wav")
        with wave.open(path, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"".join(struct.pack("<hh", *(int(20000 * math.sin(2 * math.pi * 440 * i / 48000)),) * 2)
                                   for i in range(48000)))
        macs = DP.connected_pads()
        if not macs:
            self.toast("No controller connected")
            return
        for mac in macs:                                   # each pad has its own output
            run_bg("pw-cat", "--playback", "--target", f"dualsense_bt_{DP.pad_tag(mac)}", path,
                   then=lambda r: self.toast("Tone played" if r.returncode == 0 else
                                             "Test failed (is the streaming service running?)"))

    def open_sound_settings(self, *_):
        de = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        cmd = ["systemsettings", "kcm_pulseaudio"] if "kde" in de else ["gnome-control-center", "sound"]
        try:
            subprocess.Popen(cmd)
        except OSError:
            self.toast("Could not open sound settings")

    def on_apply_stream(self, *_):
        for k, row in self.spin.items():
            self.conf[k] = row.get_value() if k in ("amp", "haptics_gain") else int(row.get_value())
        save_conf(self.conf)
        run_bg("systemctl", "--user", "restart", "ds-stream.service", then=lambda r: self.toast("Streaming restarted"))

    # ---- controls
    def page_controls(self):
        p = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Lightbar and LEDs")
        self.color = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog(), valign=Gtk.Align.CENTER)
        c = Gdk.RGBA()
        c.parse("#0050ff")
        self.color.set_rgba(c)
        self.color.connect("notify::rgba", lambda *_: self.on_lightbar())
        r = Adw.ActionRow(title="Lightbar colour")
        r.add_suffix(self.color)
        g.add(r)
        self.live_rows = [r]                               # act on a connected pad only: greyed out without one
        self.light_br = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 255, 5)
        self.light_br.set_value(255)
        self.light_br.set_size_request(220, -1)
        self.light_br.set_valign(Gtk.Align.CENTER)
        self.light_br.connect("value-changed", lambda *_: self.on_lightbar())
        r = Adw.ActionRow(title="Lightbar brightness")
        r.add_suffix(self.light_br)
        g.add(r)
        self.live_rows.append(r)
        self.sw_light = sw = Adw.SwitchRow(title="Lightbar on", active=True)
        sw.connect("notify::active", self.on_lightbar_switch)
        g.add(sw)
        pl = Adw.ComboRow(title="Player LEDs", model=Gtk.StringList.new(["Off", "1", "2", "3", "4", "5", "6", "7"]))
        self.player = pl
        pl.connect("notify::selected", self.on_player_leds)
        g.add(pl)
        self.live_rows += [sw, pl]
        ledb = Adw.ComboRow(title="Player and mute LED brightness", subtitle="Saved, and re-sent whenever the controller connects",
                            model=Gtk.StringList.new(["Bright", "Medium", "Dim"]))
        ledb.set_selected(self.conf.get("led_brightness", 0) if self.conf.get("led_brightness", 0) in (0, 1, 2) else 0)
        ledb.connect("notify::selected", self.on_led_brightness)
        g.add(ledb)
        p.add(g)
        vib = Adw.PreferencesGroup(title="Vibration strength",
                                   description="Like the PS5's intensity setting: 0 is full strength, 7 the weakest. Saved, and re-sent whenever the controller connects")
        self.atten = {}
        for key, title in (("rumble_attenuation", "Rumble and haptics reduction"), ("trigger_attenuation", "Trigger vibration reduction")):
            row = Adw.SpinRow(title=title, adjustment=Gtk.Adjustment(value=self.conf.get(key, 0), lower=0, upper=7, step_increment=1))
            row.connect("notify::value", self.on_attenuation)
            self.atten[key] = row
            vib.add(row)
        p.add(vib)
        self.trig = {}
        for side, title in (("left", "Left trigger (L2)"), ("right", "Right trigger (R2)")):
            self.live_rows.append(self.trigger_group(side, title))
            p.add(self.live_rows[-1])
        return p

    def on_player_leds(self, row, _):
        if self._busy:
            return
        if self.app.sel:                                   # ds_power sends it at connect and after idle dimming
            self.conf.setdefault("player_leds", {})[self.app.sel] = row.get_selected()
            save_conf(self.conf)
        self.ctl("player-leds", str(row.get_selected()), "instant")

    def on_led_brightness(self, row, _):
        if self._busy:
            return
        self.conf["led_brightness"] = row.get_selected()
        save_conf(self.conf)
        self.ctl_all("led-brightness", str(row.get_selected()))

    def on_attenuation(self, *_):
        if self._busy:
            return
        r, t = (int(self.atten[k].get_value()) for k in ("rumble_attenuation", "trigger_attenuation"))
        self.conf["rumble_attenuation"], self.conf["trigger_attenuation"] = r, t
        save_conf(self.conf)
        self.ctl_all("attenuation", str(r), str(t))

    def on_lightbar(self):
        if self._busy:
            return
        c, b = self.color.get_rgba(), int(self.light_br.get_value())
        if getattr(self, "_lb_timer", None):
            GLib.source_remove(self._lb_timer)
        self._lb_timer = GLib.timeout_add(250, self._send_lightbar, int(c.red * 255), int(c.green * 255), int(c.blue * 255), b)

    def _send_lightbar(self, r, g, b, br):
        self._lb_timer = None
        if self.app.sel:                                   # ds_power restores each pad's colour after idle dimming
            self.conf.setdefault("lightbars", {})[self.app.sel] = [r, g, b, br]
            self.save_light_off(False)                     # a new colour lights it again
            busy, self._busy = self._busy, True
            self.sw_light.set_active(True)
            self._busy = busy
        self.ctl("lightbar", str(r), str(g), str(b), str(br))
        return False

    def save_light_off(self, off):
        """Remember per pad that the lightbar is switched off, and save the config."""
        macs = [m for m in self.conf.get("lightbars_off") or [] if m != self.app.sel]
        self.conf["lightbars_off"] = macs + [self.app.sel] if off else macs
        save_conf(self.conf)

    def on_lightbar_switch(self, sw, _):
        if self._busy:
            return
        if self.app.sel:
            self.save_light_off(not sw.get_active())
        if sw.get_active():
            c = self.color.get_rgba()
            self.ctl("lightbar", str(int(c.red * 255)), str(int(c.green * 255)), str(int(c.blue * 255)),
                str(int(self.light_br.get_value())))
        else:
            self.ctl("lightbar", "off")

    def trigger_group(self, side, title):
        g = Adw.PreferencesGroup(title=title)
        combo = Adw.ComboRow(title="Effect", model=Gtk.StringList.new([e[0] for e in EFFECTS]))
        g.add(combo)
        rows = []
        for _ in range(3):
            row = Adw.SpinRow(adjustment=Gtk.Adjustment(value=0, lower=0, upper=255, step_increment=1))
            g.add(row)
            rows.append(row)
        self.trig[side] = (combo, rows)

        def refresh(*_):
            _, _, params = EFFECTS[combo.get_selected()]
            for i, row in enumerate(rows):
                row.set_visible(i < len(params))
                if i < len(params):
                    t, lo, hi, dflt = params[i]
                    row.set_title(t)
                    row.set_adjustment(Gtk.Adjustment(value=dflt, lower=lo, upper=hi, step_increment=1))
        combo.connect("notify::selected", refresh)
        refresh()
        b = Gtk.Button(label="Apply", css_classes=["suggested-action"], halign=Gtk.Align.START, margin_top=12)
        b.connect("clicked", lambda *_: self.on_trigger(side))
        g.add(b)
        return g

    def on_trigger(self, side):
        combo, rows = self.trig[side]
        _, name, params = EFFECTS[combo.get_selected()]
        args = ["trigger", side, name] + [str(int(r.get_value())) for r in rows[:len(params)]]
        self.ctl(*args, then=lambda r: self.toast("Trigger set" if r.returncode == 0 else "Failed: " + r.stderr[-60:]))

    # ---- power
    def page_power(self):
        p = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Idle power saving",
                                 description="Streaming, recording and any button, stick or trigger input count as activity.")
        self.dim = Adw.SpinRow(title="Turn off lightbar and LEDs after (seconds)", adjustment=Gtk.Adjustment(
            value=self.conf["dim_after"], lower=10, upper=3600, step_increment=10))
        self.off = Adw.SpinRow(title="Power off controller after (seconds, 0 = never)", adjustment=Gtk.Adjustment(
            value=self.conf["off_after"], lower=0, upper=7200, step_increment=60))
        self.sw_usb = Adw.SwitchRow(title="Prefer the USB cable when attached",
                                    subtitle="Drops Bluetooth while the cable is plugged in; pairing is kept for unplugged use")
        self.sw_usb.set_active(bool(self.conf.get("prefer_usb", True)))
        self.sw_usb.connect("notify::active", self.on_prefer_usb)
        g.add(self.sw_usb)
        self.sw_pair = Adw.SwitchRow(title="Pair automatically over USB",
                                     subtitle="Plug in a controller that is not paired to this PC and it gets paired, like on a PS5 (asks for your password once per plug-in)")
        self.sw_pair.set_active(bool(self.conf.get("auto_pair_usb", False)))
        self.sw_pair.connect("notify::active", self.on_auto_pair)
        g.add(self.sw_pair)
        self.sw_mic = Adw.SwitchRow(title="Microphone off when the controller connects",
                                    subtitle="Disables the mic stream and lights the mute LED; over USB it also mutes the microphone input")
        self.sw_mic.set_active(bool(self.conf.get("mic_muted_default", True)))
        self.sw_mic.connect("notify::active", self.on_mic_default)
        g.add(self.sw_mic)
        g.add(self.dim)
        g.add(self.off)
        b = Gtk.Button(label="Apply", css_classes=["suggested-action"], halign=Gtk.Align.START, margin_top=12)
        b.connect("clicked", self.on_apply_power)
        g.add(b)
        p.add(g)
        g2 = Adw.PreferencesGroup(title="Services")
        self.sw_power = Adw.SwitchRow(title="Power saving and mute button", subtitle="ds-power.service")
        self.sw_stream = Adw.SwitchRow(title="Always-on audio streaming", subtitle="ds-stream.service")
        self.sw_auto = Adw.SwitchRow(title="Start this app in the tray at login")
        self.sw_auto.set_active(os.path.exists(self.autostart_path()))
        self.sw_power.connect("notify::active", lambda s, _: self.on_service("ds-power", s))
        self.sw_stream.connect("notify::active", lambda s, _: self.on_service("ds-stream", s))
        self.sw_auto.connect("notify::active", self.on_autostart)
        for r in (self.sw_power, self.sw_stream, self.sw_auto):
            g2.add(r)
        p.add(g2)
        return p

    def on_prefer_usb(self, row, _):
        self.conf["prefer_usb"] = row.get_active()
        save_conf(self.conf)
        run_bg("systemctl", "--user", "restart", "ds-power.service",
               then=lambda r: self.toast("USB preferred" if row.get_active() else "Bluetooth and USB left as they are"))

    def on_mic_default(self, row, _):
        self.conf["mic_muted_default"] = row.get_active()
        save_conf(self.conf)
        run_bg("systemctl", "--user", "restart", "ds-power.service",
               then=lambda r: self.toast("Microphone off at connect" if row.get_active() else "Microphone left as the pad has it"))

    def on_auto_pair(self, row, _):
        self.conf["auto_pair_usb"] = row.get_active()
        save_conf(self.conf)
        run_bg("systemctl", "--user", "restart", "ds-power.service",
               then=lambda r: self.toast("Auto-pairing on" if row.get_active() else "Auto-pairing off"))

    def on_apply_power(self, *_):
        self.conf["dim_after"], self.conf["off_after"] = int(self.dim.get_value()), int(self.off.get_value())
        save_conf(self.conf)
        run_bg("systemctl", "--user", "restart", "ds-power.service", then=lambda r: self.toast("Power settings applied"))

    def on_service(self, unit, row):
        if self._busy:
            return
        run_bg("systemctl", "--user", "enable" if row.get_active() else "disable", "--now", unit + ".service",
               then=lambda r: self.toast(f"{unit} {'enabled' if row.get_active() else 'disabled'}"))

    @staticmethod
    def autostart_path():
        return os.path.expanduser("~/.config/autostart/dualsense-control.desktop")

    def on_autostart(self, row, _):
        if self._busy:
            return
        path = self.autostart_path()
        if row.get_active():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            open(path, "w").write(desktop_entry(hidden=True))
        elif os.path.exists(path):
            os.remove(path)

    # ---- state refresh (called from the main loop with a state dict)
    def apply_state(self, st, fw):
        self._busy = True
        pads = st["pads"]
        if pads != self.pad_macs:                          # connected pads changed: rebuild the header dropdown
            self.pad_macs = list(pads)
            self.pad_drop.set_model(Gtk.StringList.new([DP.pad_label(m) for m in pads]))
            self.pad_drop.set_visible(bool(pads))
            self.load_lightbar()
        if st["mac"] in pads and self.pad_drop.get_selected() != pads.index(st["mac"]):
            self.pad_drop.set_selected(pads.index(st["mac"]))
            self.load_lightbar()
        if st["usb"]:
            self.r_conn.set_subtitle("USB cable" + (" (Bluetooth also connected)" if st["bt"] else ""))
        elif st["bt"]:
            self.r_conn.set_subtitle("Bluetooth")
        else:
            self.r_conn.set_subtitle("Not connected - press the PS button")
        for r in self.live_rows:
            r.set_sensitive(st["connected"])
        self.bar_batt.set_visible(st["battery"] is not None)
        if st["battery"] is None:
            self.r_batt.set_subtitle("–")
        else:
            self.r_batt.set_subtitle(f"{st['battery']}%  ({st['charging']})")
            self.bar_batt.set_value(st["battery"])
        v = self._fw_verdict.get(self.app.sel)
        self.r_fw.set_subtitle((fw or "–") + (f"\n{v}" if v else ""))
        self.r_mute.set_subtitle("–" if not st["connected"] else "Muted (LED on)" if st["muted"] else "Not muted")
        text, _ = describe_hosts(st.get("hosts"), st.get("adapter"), self.conf.get("host_names"), st.get("slots"))
        self.r_hosts.set_subtitle(text if st["connected"] else "–")
        self.update_name_rows(st.get("slots"), st.get("adapter"))
        self.s_power.set_subtitle("Running" if st["power"] else "Stopped")
        self.s_stream.set_subtitle("Running" if st["stream"] else "Stopped")
        self.sw_power.set_active(st["power"])
        self.sw_stream.set_active(st["stream"])
        self._busy = False


def desktop_entry(hidden=False):
    return ("[Desktop Entry]\nType=Application\nName=DualSense Control\nComment=DualSense controller settings\n"
            f"Exec={launcher('gui')}{' --hidden' if hidden else ''}\n"
            "Icon=input-gaming-symbolic\nCategories=Settings;HardwareSettings;GTK;\nTerminal=false\n"
            f"StartupWMClass={APP_ID}\nX-GNOME-UsesNotifications=true\n")


# ------------------------------------------------------------------ application
class App(Adw.Application):
    def __init__(self, hidden=False, shots=None):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.hidden, self.shots, self.win = hidden, shots, None
        self.last, self.fw, self.warned = None, {}, set()          # warned: pads already reported as low on battery
        self.sel, self.pads = None, []                     # pad the window controls; every connected pad
        self.tray = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        self.hold()                                        # keep running with the window closed
        quit_a = Gio.SimpleAction.new("quit", None)
        quit_a.connect("activate", lambda *_: self.quit())
        self.add_action(quit_a)
        self.tray = Tray(self.show_window, self.quit)
        self.install_desktop_file()
        GLib.timeout_add_seconds(2, self.poll)
        self.poll()

    def install_desktop_file(self):
        path = os.path.expanduser(f"~/.local/share/applications/{APP_ID}.desktop")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not os.path.exists(path) or open(path).read() != desktop_entry():
                open(path, "w").write(desktop_entry())
        except OSError:
            pass

    def do_activate(self):
        if self.hidden and self.win is None:
            self.hidden = False                            # first activation of an autostarted tray app
            self.win = Window(self)
            return
        self.show_window()
        if self.shots:
            GLib.timeout_add(1500, self.take_shots)

    def show_window(self):
        if self.win is None:
            self.win = Window(self)
        self.win.present()

    def poll(self):
        def work():
            pads = DP.connected_pads()
            sel = self.sel if self.sel in pads else (pads[0] if pads else None)
            st = read_state(sel, pads)
            fw = self.fw.get(sel, "") if sel else ""
            if sel and not fw:
                fw = firmware(sel)
            GLib.idle_add(self.on_state, st, fw)
        threading.Thread(target=work, daemon=True).start()
        return True

    def on_state(self, st, fw):
        self.sel, self.pads = st["mac"], st["pads"]
        self.fw = {m: f for m, f in self.fw.items() if m in self.pads}
        if self.sel:
            self.fw[self.sel] = fw
        prev = self.last
        self.last = st
        if self.win:
            self.win.apply_state(st, fw)
        bats = st["batteries"]
        if st["connected"]:
            def one(m):
                return f"{bats[m][0]}%" if bats[m][0] is not None else "battery unknown"
            tip = one(st["pads"][0]) if len(st["pads"]) == 1 else ", ".join(f"{DP.pad_label(m)} {one(m)}" for m in st["pads"])
            self.tray.update("input-gaming-symbolic", f"DualSense connected, {tip}", "Active")
        else:
            self.tray.update("input-gaming-symbolic", "DualSense not connected", "Passive")
        before = set(prev["pads"]) if prev else set(st["pads"])
        for m in sorted(set(st["pads"]) - before):
            self.notify("conn-" + m, f"{DP.pad_label(m)} connected")
        for m in sorted(before - set(st["pads"])):
            self.notify("conn-" + m, f"{DP.pad_label(m)} disconnected")
        alerts, self.warned = battery_alerts(bats, self.warned)   # every connected pad, not only the one the window shows
        for m, cap in alerts:
            self.notify("batt-" + m, f"{DP.pad_label(m)}: battery low ({cap}%)")

    def notify(self, nid, text):
        n = Gio.Notification.new("DualSense")
        n.set_body(text)
        self.send_notification(nid, n)

    def take_shots(self):
        os.makedirs(self.shots, exist_ok=True)
        pages = list(self.win.pages)

        def shot(i=0):
            if i >= len(pages):
                self.quit()
                return False
            self.win.stack.set_visible_child_name(pages[i])
            GLib.timeout_add(500, lambda: (save_png(self.win, os.path.join(self.shots, pages[i] + ".png")), shot(i + 1), False)[2])
            return False
        shot()
        return False


def save_png(win, path):
    w, h = win.get_width(), win.get_height()
    paintable = Gtk.WidgetPaintable.new(win)
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, w, h)
    node = snap.to_node()
    tex = win.get_native().get_renderer().render_texture(node, None)
    tex.save_to_png(path)


def main():
    ap = argparse.ArgumentParser(description="settings app (tray)")
    ap.add_argument("--hidden", action="store_true", help="start in the tray (used by autostart)")
    ap.add_argument("--shots", metavar="DIR", help="render each page to DIR/<page>.png and exit (testing)")
    a = ap.parse_args()
    app = App(hidden=a.hidden, shots=a.shots)
    sys.exit(app.run([sys.argv[0]]))


if __name__ == "__main__":
    main()
