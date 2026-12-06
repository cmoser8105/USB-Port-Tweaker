#!/usr/bin/env python3
"""
USB Port Tweaker  -  a GUI for inspecting and tuning your motherboard's USB ports.

Runs on Linux (full control via sysfs / usbfs) and Windows (PnP, power and
registry settings).  Pure Python 3.8+ standard library, no extra packages.

    python3 usb_port_tweaker.py            # normal start
    python3 usb_port_tweaker.py --demo     # simulated machine, safe to play with
    python3 usb_port_tweaker.py --list     # print the USB tree in the terminal

Most changes need administrator rights (Linux: root, Windows: "Run as
administrator").  Without them the program runs read-only and offers to
relaunch itself elevated.
"""

import argparse
import ctypes
import datetime
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

try:
    import fcntl  # POSIX only
except ImportError:  # Windows
    fcntl = None

APP = "USB Port Tweaker"
VERSION = "1.0"


# ---------------------------------------------------------------------------
# Shared data model
# ---------------------------------------------------------------------------

class TweakError(Exception):
    """A change the user asked for could not be made; message is user-facing."""


@dataclass
class Setting:
    key: str
    label: str
    kind: str                      # bool | choice | int | text
    value: object
    choices: list = field(default_factory=list)   # [(value, label), ...]
    help: str = ""
    writable: bool = True
    lo: Optional[int] = None
    hi: Optional[int] = None
    warn: dict = field(default_factory=dict)       # value -> confirmation text
    meta: dict = field(default_factory=dict)


@dataclass
class Action:
    key: str
    label: str
    desc: str
    danger: Optional[str] = None   # confirmation text
    disruptive: bool = False       # cuts devices below this node


@dataclass
class Node:
    id: str
    parent: Optional[str]
    kind: str                      # controller|roothub|hub|port|device|interface
    name: str
    status: str = ""
    speed: str = ""
    power: str = ""
    power_ma: int = 0
    path: str = ""
    order: list = field(default_factory=list)
    info: Dict[str, str] = field(default_factory=dict)
    settings: List[Setting] = field(default_factory=list)
    actions: List[Action] = field(default_factory=list)
    tags: set = field(default_factory=set)
    meta: dict = field(default_factory=dict)
    style: str = ""


def natkey(s):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", str(s))]


USB_CLASSES = {
    0x00: "Per-interface", 0x01: "Audio", 0x02: "Communications", 0x03: "HID",
    0x05: "Physical", 0x06: "Imaging", 0x07: "Printer", 0x08: "Mass Storage",
    0x09: "Hub", 0x0A: "CDC Data", 0x0B: "Smart Card", 0x0D: "Content Security",
    0x0E: "Video", 0x0F: "Personal Healthcare", 0x10: "Audio/Video",
    0x11: "Billboard", 0x12: "USB-C Bridge", 0xDC: "Diagnostic",
    0xE0: "Wireless / Bluetooth", 0xEF: "Miscellaneous",
    0xFE: "Application Specific", 0xFF: "Vendor Specific",
}

SPEEDS = {
    "1.5": "Low 1.5 Mb/s", "12": "Full 12 Mb/s", "480": "High 480 Mb/s",
    "5000": "Super 5 Gb/s", "10000": "Super+ 10 Gb/s", "20000": "Super+ 20 Gb/s",
    "40000": "USB4 40 Gb/s", "80000": "USB4 80 Gb/s",
}


def class_name(code):
    try:
        return USB_CLASSES.get(int(code, 16), f"0x{code}")
    except (TypeError, ValueError):
        return str(code)


class Backend:
    name = "base"
    simulate = False

    def is_admin(self) -> bool: return False
    def scan(self) -> List[Node]: return []
    def apply(self, node: Node, key: str, value) -> dict: raise TweakError("Not supported")
    def action(self, node: Node, key: str) -> str: raise TweakError("Not supported")
    def global_settings(self) -> List[Setting]: return []
    def apply_global(self, key: str, value) -> dict: raise TweakError("Not supported")
    def presets(self): return []
    def run_preset(self, key, nodes) -> List[str]: return []
    def persistence(self, journal) -> Dict[str, str]: return {}
    def match_key(self, node: Node) -> str: return node.id
    def limitations(self) -> str: return ""

    @staticmethod
    def find_setting(node, key):
        for s in node.settings:
            if s.key == key:
                return s
        raise TweakError(f"'{key}' is not available on {node.name}")


# ---------------------------------------------------------------------------
# usb.ids name lookup (optional, Linux)
# ---------------------------------------------------------------------------

class UsbIds:
    PATHS = ["/usr/share/hwdata/usb.ids", "/usr/share/misc/usb.ids",
             "/var/lib/usbutils/usb.ids", "/usr/share/usb.ids"]

    def __init__(self):
        self.vendors, self.products, self.loaded = {}, {}, False

    def _load(self):
        self.loaded = True
        for p in self.PATHS:
            if not os.path.exists(p):
                continue
            vid = None
            try:
                with open(p, encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if line.startswith("C ") or line.startswith("AT "):
                            break  # class section starts, vendors done
                        if not line.strip() or line.startswith("#"):
                            continue
                        if line[0] != "\t":
                            vid, _, nm = line.strip().partition("  ")
                            self.vendors[vid.lower()] = nm
                        elif line[1] != "\t" and vid:
                            pid, _, nm = line.strip().partition("  ")
                            self.products[(vid.lower(), pid.lower())] = nm
            except OSError:
                pass
            return

    def lookup(self, vid, pid):
        if not self.loaded:
            self._load()
        vid, pid = (vid or "").lower(), (pid or "").lower()
        return self.vendors.get(vid, ""), self.products.get((vid, pid), "")


# ---------------------------------------------------------------------------
# Linux backend (sysfs + usbfs)
# ---------------------------------------------------------------------------

class _CtrlTransfer(ctypes.Structure):
    _fields_ = [("bRequestType", ctypes.c_uint8), ("bRequest", ctypes.c_uint8),
                ("wValue", ctypes.c_uint16), ("wIndex", ctypes.c_uint16),
                ("wLength", ctypes.c_uint16), ("timeout", ctypes.c_uint32),
                ("data", ctypes.c_void_p)]


USBDEVFS_CONTROL = (3 << 30) | (ctypes.sizeof(_CtrlTransfer) << 16) | (ord("U") << 8) | 0
USBDEVFS_RESET = (ord("U") << 8) | 20
USB_PORT_FEAT_POWER = 8


class LinuxBackend(Backend):
    name = "Linux (sysfs)"

    def __init__(self, sysroot="/sys", devroot="/dev", procroot="/proc", simulate=False):
        self.sys, self.dev, self.proc = sysroot, devroot, procroot
        self.simulate = simulate
        self.usbdev = os.path.join(sysroot, "bus/usb/devices")
        self.ids = UsbIds()
        self._pci_names = {}

    # ---- low level -------------------------------------------------------
    def is_admin(self):
        return self.simulate or os.geteuid() == 0

    @staticmethod
    def _rd(*parts):
        try:
            with open(os.path.join(*parts), encoding="utf-8", errors="replace") as f:
                return f.read().strip()
        except (OSError, ValueError):
            return None

    @staticmethod
    def _writable(path):
        try:
            return bool(os.stat(path).st_mode & 0o222)
        except OSError:
            return False

    def _wr(self, path, value):
        if not os.path.exists(path):
            raise TweakError(f"{self._pretty(path)} does not exist - your kernel or "
                             "hardware does not support this option.")
        try:
            with open(path, "w") as f:
                f.write(str(value))
        except PermissionError:
            raise TweakError("Permission denied - run the program as root.")
        except OSError as e:
            raise TweakError(f"The kernel rejected '{value}' for {self._pretty(path)}: "
                             f"{e.strerror or e}")
        if self.simulate:
            self._simulate_side_effects(path, str(value))

    def _pretty(self, path):
        """Show demo paths as the real /sys path they stand for."""
        if path.startswith(self.sys):
            return "/sys" + path[len(self.sys):]
        if path.startswith(self.proc):
            return "/proc" + path[len(self.proc):]
        return path

    def _simulate_side_effects(self, path, value):
        if path.endswith("power/control"):
            with open(os.path.join(os.path.dirname(path), "runtime_status"), "w") as f:
                f.write("suspended\n" if value == "auto" else "active\n")

    def _setting(self, base, attr, label, kind, help="", choices=None, t="1", f="0",
                 truthy=("1", "y", "yes", "enabled", "on"), lo=None, hi=None,
                 warn=None, key=None, writable=True):
        path = os.path.join(base, attr)
        raw = self._rd(path)
        if raw is None:
            return None
        if kind == "bool":
            val = raw.lower() in truthy
        elif kind == "int":
            try:
                val = int(raw, 0)
            except ValueError:
                val = None
        else:
            val = raw
        if kind == "choice" and choices and raw not in [c[0] for c in choices]:
            choices = list(choices) + [(raw, raw)]
        return Setting(key or attr, label, kind, val, choices or [], help,
                       writable and self._writable(path), lo, hi, warn or {},
                       {"attr": attr, "t": t, "f": f, "base": base})

    # ---- scanning ----------------------------------------------------------
    def scan(self):
        nodes: Dict[str, Node] = {}
        if not os.path.isdir(self.usbdev):
            return []
        names = sorted(os.listdir(self.usbdev), key=natkey)
        devs = [n for n in names if ":" not in n]
        ifaces = [n for n in names if ":" in n]
        iface_by_dev = {}
        for i in ifaces:
            iface_by_dev.setdefault(i.split(":")[0], []).append(i)
        acpi = self._acpi_wakeup()

        for n in devs:
            p = os.path.join(self.usbdev, n)
            if n.startswith("usb"):
                ctrl_path = os.path.dirname(os.path.realpath(p))
                cid = "ctrl:" + os.path.basename(ctrl_path)
                if cid not in nodes:
                    nodes[cid] = self._controller_node(cid, ctrl_path, acpi)
                parent = cid
            else:
                bus, path = n.split("-", 1)
                parts = path.split(".")
                hub = f"usb{bus}" if len(parts) == 1 else f"{bus}-{'.'.join(parts[:-1])}"
                parent = f"port:{hub}-port{parts[-1]}"
            dev = self._device_node(n, parent, iface_by_dev.get(n, []))
            nodes[dev.id] = dev
            # ports of hubs
            for pd in self._port_dirs(n):
                pn = self._port_node(n, pd)
                nodes[pn.id] = pn
            for i in iface_by_dev.get(n, []):
                if dev.kind in ("hub", "roothub"):
                    continue  # hub interface is internal plumbing
                inode = self._iface_node(i, dev.id)
                nodes[inode.id] = inode

        # fix parents that do not exist (very old kernels have no port dirs)
        for nd in list(nodes.values()):
            if nd.parent and nd.parent not in nodes and nd.parent.startswith("port:"):
                hub = nd.parent[5:].rsplit("-port", 1)[0]
                nd.parent = hub if hub in nodes else None

        # simulated physical effect: devices on disabled ports disappear
        if self.simulate:
            def gone(nd):
                while nd is not None and nd.parent:
                    par = nodes.get(nd.parent)
                    if par is None:
                        return False
                    if (par.kind == "port" and par.status == "disabled") or \
                            par.status == "unbound":
                        return True
                    nd = par
                return False
            for k in [k for k, nd in nodes.items() if nd.kind != "port" and gone(nd)]:
                del nodes[k]

        # port status + power totals
        children = {}
        for nd in nodes.values():
            children.setdefault(nd.parent, []).append(nd)
        for nd in nodes.values():
            if nd.kind == "port":
                kids = [c for c in children.get(nd.id, []) if c.kind in ("device", "hub")]
                if nd.status != "disabled":
                    nd.status = "connected" if kids else "empty"
                if kids:
                    nd.info["Connected device"] = f"{kids[0].name} ({kids[0].id})"
                    nd.tags |= kids[0].tags
                    nd.power = kids[0].power
                nd.style = nd.status
        for nd in nodes.values():
            if nd.kind in ("hub", "roothub"):
                total = self._sum_power(nd.id, children)
                nd.info["Power drawn by devices below"] = f"{total} mA (declared)"
                if nd.kind == "roothub":
                    nd.power = f"{total} mA"
        return sorted(nodes.values(), key=lambda x: x.order)

    def _sum_power(self, nid, children):
        total = 0
        for c in children.get(nid, []):
            if c.kind in ("device", "hub"):
                total += c.power_ma
            if c.kind in ("port",):
                total += self._sum_power(c.id, children)
        return total

    def _port_dirs(self, devname):
        base = os.path.join(self.usbdev, devname)
        try:
            out = []
            for sub in os.listdir(base):
                if ":" in sub:
                    d = os.path.join(base, sub)
                    for e in os.listdir(d):
                        if re.fullmatch(re.escape(devname) + r"-port\d+", e):
                            out.append(os.path.join(d, e))
            return sorted(out, key=natkey)
        except OSError:
            return []

    def _acpi_wakeup(self):
        out = {}
        txt = self._rd(self.proc, "acpi/wakeup")
        for line in (txt or "").splitlines()[1:]:
            f = line.split()
            if len(f) >= 4 and f[3].startswith("pci:"):
                out[f[3][4:]] = (f[0], "enabled" in f[2])
        return out

    def _pci_name(self, addr, base):
        if addr in self._pci_names:
            return self._pci_names[addr]
        name = ""
        if not self.simulate and shutil.which("lspci"):
            try:
                r = subprocess.run(["lspci", "-s", addr], capture_output=True,
                                   text=True, timeout=3)
                name = r.stdout.strip().split(": ", 1)[-1]
            except (OSError, subprocess.SubprocessError):
                pass
        if not name:
            name = self._rd(base, "label") or ""
        self._pci_names[addr] = name
        return name

    def _controller_node(self, cid, path, acpi):
        addr = os.path.basename(path)
        cls = (self._rd(path, "class") or "").lower()
        kind = {"0x0c0330": "xHCI (USB 3.x)", "0x0c0320": "EHCI (USB 2.0)",
                "0x0c0310": "OHCI (USB 1.1)", "0x0c0300": "UHCI (USB 1.1)",
                "0x0c0340": "USB4 host"}.get(cls, "USB host controller")
        drv = os.path.basename(os.path.realpath(os.path.join(path, "driver"))) \
            if os.path.exists(os.path.join(path, "driver")) else "none"
        pretty = self._pci_name(addr, path) or kind
        n = Node(cid, None, "controller", f"{pretty}", path=path,
                 order=[0] + natkey(addr), status=drv)
        n.info.update({
            "Controller type": kind, "Address": addr,
            "Vendor:Device": f"{(self._rd(path, 'vendor') or '?')[2:]}:"
                             f"{(self._rd(path, 'device') or '?')[2:]}",
            "Driver": drv, "IRQ": self._rd(path, "irq") or "",
            "Runtime PM status": self._rd(path, "power/runtime_status") or "",
            "Sysfs path": self._pretty(path),
        })
        for s in [
            self._setting(path, "power/control", "Controller runtime power management", "choice",
                          "on = controller stays powered; auto = may enter a low-power "
                          "state when nothing is plugged in (saves power, can add latency "
                          "or cause missed hot-plugs on some boards).",
                          choices=[("on", "on - always powered"), ("auto", "auto - allow idle")]),
            self._setting(path, "d3cold_allowed", "Allow deepest sleep (D3cold)", "bool",
                          "Lets the platform fully cut power to the controller when idle. "
                          "Disable if ports stop responding after idle/suspend."),
            self._setting(path, "power/wakeup", "Controller can wake the system (PM)", "choice",
                          "Kernel-level wake permission for this controller.",
                          choices=[("enabled", "enabled"), ("disabled", "disabled")]),
        ]:
            if s:
                n.settings.append(s)
        if addr in acpi:
            nm, en = acpi[addr]
            n.settings.append(Setting("acpi_wake", f"ACPI wake source ({nm})", "bool", en,
                                      help="Whether the motherboard firmware may wake the PC "
                                           "from sleep through this controller (keyboard/mouse "
                                           "wake). Turn off to stop USB devices waking the PC.",
                                      writable=True, meta={"acpi": nm}))
            n.info["ACPI device"] = nm
        n.actions += [
            Action("ctrl_rebind", "Restart controller (unbind + rebind driver)",
                   "Resets every port on this controller. Fixes 'dead' ports without "
                   "rebooting.", danger="All devices on this controller - possibly your "
                   "keyboard and mouse - will disconnect for a few seconds.", disruptive=True),
        ]
        if os.path.exists(os.path.join(path, "reset")):
            n.actions.append(Action("ctrl_reset", "PCI function reset",
                                    "Hard-resets the controller at PCI level (deeper than a "
                                    "driver restart).", danger="Devices on this controller "
                                    "will disconnect. Use only if a driver restart did not help.",
                                    disruptive=True))
        return n

    def _device_node(self, name, parent, ifaces):
        p = os.path.join(self.usbdev, name)
        r = lambda a: self._rd(p, a)
        vid, pid = r("idVendor") or "", r("idProduct") or ""
        vname, pname = self.ids.lookup(vid, pid)
        is_root = name.startswith("usb")
        is_hub = r("bDeviceClass") == "09"
        product = r("product") or pname or ("Hub" if is_hub else "Unknown device")
        manu = r("manufacturer") or vname
        kind = "roothub" if is_root else ("hub" if is_hub else "device")
        speed_raw = r("speed") or ""
        maxp = r("bMaxPower") or ""
        try:
            power_ma = int(re.sub(r"\D", "", maxp) or 0)
        except ValueError:
            power_ma = 0
        tags = set()
        classes = []
        for i in ifaces:
            c = self._rd(self.usbdev, i, "bInterfaceClass")
            pr = self._rd(self.usbdev, i, "bInterfaceProtocol")
            classes.append(class_name(c))
            if c == "03":
                tags.add("hid")
                if pr == "01":
                    tags.add("keyboard")
                if pr == "02":
                    tags.add("mouse")
            if c == "08":
                tags.add("storage")
            if c in ("0e",):
                tags.add("video")
            if c == "01":
                tags.add("audio")
            if c == "e0":
                tags.add("bluetooth")
        if is_hub:
            tags.add("hub")
        authorized = r("authorized")
        rt = r("power/runtime_status") or ""
        status = "blocked" if authorized == "0" else (rt or "active")
        if is_root:
            ver = r("version") or ""
            label = f"Root hub - USB {ver.strip()}" + (f"  ({r('maxchild')} ports)" if r("maxchild") else "")
        else:
            label = product + (f"  [{manu}]" if manu and manu not in product else "")
        n = Node(name, parent, kind, label, status=status,
                 speed=SPEEDS.get(speed_raw, speed_raw and speed_raw + " Mb/s"),
                 power=maxp if not is_root else "", power_ma=power_ma, path=p,
                 order=[1] + natkey(name), tags=tags)
        n.style = "blocked" if status == "blocked" else ("suspended" if rt == "suspended" else "")
        n.info.update({
            "Kernel name": name, "Product": product, "Manufacturer": manu or "",
            "Serial": r("serial") or "", "VID:PID": f"{vid}:{pid}",
            "USB version": (r("version") or "").strip(), "Speed": n.speed,
            "Device class": class_name(r("bDeviceClass")),
            "Interface classes": ", ".join(dict.fromkeys(classes)),
            "Max power (declared)": maxp, "Bus / device #": f"{r('busnum')} / {r('devnum')}",
            "Configurations": r("bNumConfigurations") or "",
            "Removable": r("removable") or "", "Lanes rx/tx": f"{r('rx_lanes') or '-'}/{r('tx_lanes') or '-'}",
            "LTM capable": r("ltm_capable") or "", "Device quirks": r("quirks") or "",
            "Runtime PM status": rt,
            "Time active (ms)": r("power/runtime_active_time") or "",
            "Time suspended (ms)": r("power/runtime_suspended_time") or "",
            "Connected for (ms)": r("power/connected_duration") or "",
            "USB3 LPM U1 / U2": f"{r('power/usb3_hardware_lpm_u1') or '-'} / "
                                f"{r('power/usb3_hardware_lpm_u2') or '-'}",
            "Sysfs path": self._pretty(os.path.realpath(p)),
        })
        if is_hub or is_root:
            n.info["Downstream ports"] = r("maxchild") or ""
        n.meta.update({"vid": vid, "pid": pid, "busnum": r("busnum"), "devnum": r("devnum")})

        S = []
        S.append(self._setting(p, "authorized", "Device enabled (authorized)", "bool",
                               "Unticking logically disconnects the device: drivers are "
                               "detached and it stops working until re-enabled. It keeps "
                               "bus power.",
                               warn={False: "The device will stop working until you "
                                            "enable it again."}))
        S.append(self._setting(p, "power/control", "Runtime power management", "choice",
                               "on = never suspend (best for mice, keyboards, audio, "
                               "devices that drop out). auto = let the kernel suspend it "
                               "when idle (saves power).",
                               choices=[("on", "on - never suspend"),
                                        ("auto", "auto - suspend when idle")]))
        S.append(self._setting(p, "power/autosuspend_delay_ms", "Autosuspend delay (ms)", "int",
                               "Idle time before the device is suspended when power "
                               "management is 'auto'. -1 = never.", lo=-1, hi=3_600_000))
        S.append(self._setting(p, "power/wakeup", "Can wake the computer", "choice",
                               "Allow this device (key press, mouse move, network packet) "
                               "to wake the PC from sleep.",
                               choices=[("enabled", "enabled"), ("disabled", "disabled")]))
        S.append(self._setting(p, "power/persist", "USB persist across suspend", "bool",
                               "Keep the device's identity across suspend/resume even if "
                               "power is lost. Keep on for storage to avoid lost mounts."))
        S.append(self._setting(p, "avoid_reset_quirk", "Avoid reset quirk", "bool",
                               "Tell the kernel not to reset this device (for devices that "
                               "crash or change identity on reset)."))
        S.append(self._setting(p, "power/usb2_hardware_lpm", "USB 2.0 Link Power Management (L1)",
                               "bool", "Hardware LPM saves power but some devices glitch or "
                               "disconnect with it. Turn off if a USB 2 device is flaky.",
                               truthy=("1", "y", "enabled")))
        S.append(self._setting(p, "power/usb2_lpm_l1_timeout", "USB 2.0 LPM L1 timeout (µs)",
                               "int", "Idle time before entering L1.", lo=0, hi=65535))
        S.append(self._setting(p, "power/usb2_lpm_besl", "USB 2.0 LPM BESL", "int",
                               "Best Effort Service Latency value (0-15).", lo=0, hi=15))
        if not is_root:
            try:
                ncfg = int(r("bNumConfigurations") or 1)
            except ValueError:
                ncfg = 1
            S.append(self._setting(p, "bConfigurationValue", "Active configuration", "int",
                                   f"Select configuration 1-{ncfg}; 0 unconfigures the device "
                                   "(it stays connected but no interfaces exist).",
                                   lo=0, hi=ncfg, warn={0: "The device will stop working."}))
        if is_root:
            S.append(self._setting(p, "authorized_default", "Default for NEW devices on this bus",
                                   "choice", "Security lockdown: decide whether devices plugged "
                                   "in from now on are enabled automatically.",
                                   choices=[("1", "1 - authorize all"), ("0", "0 - block all new"),
                                            ("2", "2 - only internal/hard-wired"),
                                            ("-1", "-1 - kernel default")]))
            S.append(self._setting(p, "interface_authorized_default",
                                   "Enable new interfaces by default", "bool",
                                   "If off, new devices connect but each interface must be "
                                   "enabled by hand (fine-grained lockdown)."))
        n.settings = [s for s in S if s]

        acts = []
        if not is_root:
            acts += [
                Action("reset", "Reset device", "Sends a USB port reset to this device - "
                       "like a quick re-plug. Fixes many frozen devices.",
                       danger="The device will briefly disconnect.", disruptive=True),
                Action("reauth", "Soft re-plug (disable + enable)",
                       "Logically unplugs and re-plugs the device without cutting power.",
                       disruptive=True),
                Action("suspend", "Suspend now", "Sets power management to 'auto' with a 0 ms "
                       "delay so the kernel suspends it as soon as it is idle."),
                Action("wake", "Keep awake", "Sets power management to 'on'."),
                Action("unbind_all", "Detach all drivers", "Unbinds every interface driver "
                       "(device stays powered but unused, e.g. to hand it to a VM).",
                       danger="The device will stop working until drivers are re-probed or "
                       "it is re-plugged.", disruptive=True),
                Action("reprobe_all", "Re-probe drivers", "Asks the kernel to find and bind "
                       "drivers for all interfaces again."),
                Action("remove", "Logically remove", "Removes the device from the system "
                       "until it is physically re-plugged or its port is power-cycled.",
                       danger="The device disappears until re-plugged or its port is "
                       "power-cycled.", disruptive=True),
            ]
        if is_hub or is_root:
            acts.append(Action("hub_cycle_all", "Power-cycle every port on this hub",
                               "Turns each port off for 2 s and back on.",
                               danger="Every device below this hub will disconnect.",
                               disruptive=True))
        n.actions = acts
        return n

    def _port_node(self, hubname, pdir):
        pname = os.path.basename(pdir)
        num = int(pname.rsplit("port", 1)[1])
        r = lambda a: self._rd(pdir, a)
        ctype = r("connect_type") or ""
        disabled = r("disable") == "1"
        peer = os.path.basename(os.path.realpath(os.path.join(pdir, "peer"))) \
            if os.path.exists(os.path.join(pdir, "peer")) else ""
        label = f"Port {num}"
        if ctype and ctype not in ("unknown",):
            label += f"  ({ctype})"
        n = Node(f"port:{pname}", hubname, "port", label, path=pdir,
                 order=[2] + natkey(hubname) + [num],
                 status="disabled" if disabled else "")
        n.meta.update({"hub": hubname, "port": num})
        n.info.update({
            "Port": pname, "Number on hub": str(num), "Connect type": ctype,
            "Location": r("location") or "", "Link state": r("state") or "",
            "Over-current events": r("over_current_count") or "",
            "Companion port (USB2<->USB3 pair)": peer,
            "Port quirks": r("quirks") or "", "USB3 LPM permit": r("usb3_lpm_permit") or "",
            "Sysfs path": self._pretty(os.path.realpath(pdir)),
        })
        S = [
            self._setting(pdir, "disable", "Port disabled (power off)", "bool",
                          "Turns the port's VBUS power and data off. Whatever is plugged in "
                          "disconnects and charging stops (only on hubs/boards with per-port "
                          "power switching; otherwise data is cut but power may stay on).",
                          warn={True: "Whatever is plugged into this port will lose power "
                                      "and disconnect."}),
            self._setting(pdir, "power/pm_qos_no_power_off", "Never power off this port when idle",
                          "bool", "If off, the kernel may cut power to this port when the "
                          "device is suspended (saves power, may break charging/wake)."),
            self._setting(pdir, "usb3_lpm_permit", "USB 3 link power states allowed", "choice",
                          "Which low-power link states (U1/U2) this port may enter. '0' "
                          "disables USB3 LPM - fixes stutter/dropouts on many USB3 devices.",
                          choices=[("u1_u2", "u1_u2 - both"), ("u1", "u1 only"),
                                   ("0", "0 - none (max performance)")]),
            self._setting(pdir, "early_stop", "Stop retrying a failing device early", "bool",
                          "Give up enumeration quickly on a broken device so it does not "
                          "stall the rest of the hub.", truthy=("1", "yes", "y")),
            self._setting(pdir, "quirks", "Port quirks (hex bitmask)", "text",
                          "0x1 = old enumeration scheme (helps some cheap devices), "
                          "0x2 = fast enumeration. Use 00000000 for none."),
            self._setting(pdir, "connect_type", "Connect type", "text",
                          "hotplug = external socket, hardwired = internal device, "
                          "not used = unwired pin.", writable=False),
        ]
        n.settings = [s for s in S if s]
        n.actions = [
            Action("port_cycle", "Power-cycle port", "Turns the port off for 2 seconds and "
                   "back on - the software equivalent of unplugging and re-plugging.",
                   danger="Whatever is plugged in will disconnect briefly.", disruptive=True),
            Action("port_off", "Turn port off", "Disables the port (cuts power where "
                   "supported).", danger="The device on this port will disconnect.",
                   disruptive=True),
            Action("port_on", "Turn port on", "Re-enables a disabled port."),
            Action("port_off_raw", "Raw hub request: VBUS off",
                   "Sends a ClearPortFeature(PORT_POWER) directly to the hub like 'uhubctl'. "
                   "Works on some hubs where the option above does not.",
                   danger="The device on this port will lose power.", disruptive=True),
            Action("port_on_raw", "Raw hub request: VBUS on",
                   "Sends SetPortFeature(PORT_POWER) directly to the hub."),
        ]
        return n

    def _iface_node(self, name, parent):
        p = os.path.join(self.usbdev, name)
        r = lambda a: self._rd(p, a)
        c = r("bInterfaceClass")
        drv = os.path.basename(os.path.realpath(os.path.join(p, "driver"))) \
            if os.path.exists(os.path.join(p, "driver")) else ""
        cname = class_name(c)
        extra = {("03", "01"): " - keyboard", ("03", "02"): " - mouse"}.get(
            (c, r("bInterfaceProtocol")), "")
        n = Node(f"if:{name}", parent, "interface",
                 f"Interface {name.split(':')[1]}: {cname}{extra}",
                 status=drv or "no driver", path=p, order=[3] + natkey(name))
        if r("authorized") == "0":
            n.status, n.style = "blocked", "blocked"
        n.info.update({
            "Interface": name, "Class": f"{cname} ({c})",
            "Subclass / protocol": f"{r('bInterfaceSubClass')} / {r('bInterfaceProtocol')}",
            "Driver": drv or "(none)", "Endpoints": r("bNumEndpoints") or "",
            "Description": r("interface") or "", "Modalias": r("modalias") or "",
        })
        s = self._setting(p, "authorized", "Interface enabled", "bool",
                          "Disable just this function of a multi-function device (e.g. "
                          "block the storage part of a phone, keep charging).",
                          warn={False: "This function of the device will stop working."})
        n.settings = [s] if s else []
        n.actions = [
            Action("iface_unbind", "Unbind driver", f"Detach '{drv or 'driver'}' from this "
                   "interface.", danger="This function of the device will stop working.",
                   disruptive=True),
            Action("iface_reprobe", "Re-probe driver", "Ask the kernel to bind a driver "
                   "again."),
        ]
        n.meta["driver"] = drv
        return n

    # ---- changes -----------------------------------------------------------
    @staticmethod
    def _encode(s, value):
        if s.kind == "bool":
            return s.meta.get("t", "1") if value else s.meta.get("f", "0")
        return str(value)

    def apply(self, node, key, value):
        s = self.find_setting(node, key)
        if not s.writable:
            raise TweakError(f"'{s.label}' is read-only.")
        if key == "acpi_wake":
            return self._set_acpi_wake(s.meta["acpi"], bool(value))
        raw = self._encode(s, value)
        path = os.path.join(s.meta["base"], s.meta["attr"])
        self._wr(path, raw)
        return {"path": self._pretty(path), "raw": raw, "attr": s.meta["attr"],
                "kind": node.kind, "vid": node.meta.get("vid"), "pid": node.meta.get("pid"),
                "kname": os.path.basename(node.path)}

    def _set_acpi_wake(self, name, enable):
        wake = self._acpi_wakeup()
        cur = next((en for (nm, en) in wake.values() if nm == name), None)
        if cur is None:
            raise TweakError(f"ACPI device {name} not found in /proc/acpi/wakeup")
        if cur != enable:
            path = os.path.join(self.proc, "acpi/wakeup")
            if self.simulate:
                txt = self._rd(path)
                txt = re.sub(rf"^({name}\s+\S+\s+)\*(enabled|disabled)",
                             lambda m: m.group(1) + ("*enabled" if enable else "*disabled"),
                             txt, flags=re.M)
                with open(path, "w") as f:
                    f.write(txt + "\n")
            else:
                self._wr(path, name)
        return {"acpi": name, "raw": "enabled" if enable else "disabled", "kind": "acpi"}

    def _usbfs(self, busnum, devnum):
        if fcntl is None:
            raise TweakError("usbfs is not available on this platform")
        path = os.path.join(self.dev, "bus/usb", f"{int(busnum):03d}", f"{int(devnum):03d}")
        try:
            return os.open(path, os.O_RDWR)
        except PermissionError:
            raise TweakError("Permission denied opening " + path + " - run as root.")
        except OSError as e:
            raise TweakError(f"Cannot open {path}: {e.strerror}")

    def _hub_port_power(self, port_node, on):
        hub = port_node.meta["hub"]
        hp = os.path.join(self.usbdev, hub)
        if self.simulate:
            self._wr(os.path.join(port_node.path, "disable"), "0" if on else "1")
            return
        fd = self._usbfs(self._rd(hp, "busnum"), self._rd(hp, "devnum"))
        try:
            ct = _CtrlTransfer(0x23, 3 if on else 1, USB_PORT_FEAT_POWER,
                               port_node.meta["port"], 0, 1000, None)
            fcntl.ioctl(fd, USBDEVFS_CONTROL, ct)
        except OSError as e:
            raise TweakError(f"Hub rejected the port-power request ({e.strerror}). Many "
                             "hubs and most motherboards do not switch VBUS per port.")
        finally:
            os.close(fd)

    def _port_disable(self, port_node, off):
        path = os.path.join(port_node.path, "disable")
        if os.path.exists(path):
            self._wr(path, "1" if off else "0")
        else:
            self._hub_port_power(port_node, not off)

    def _ports_of(self, nodes_hint, hubname):
        return [self._port_node(hubname, d) for d in self._port_dirs(hubname)]

    def action(self, node, key):
        p = node.path
        name = os.path.basename(p)
        if key == "reset":
            if self.simulate:
                return f"[demo] USBDEVFS_RESET sent to {name}"
            fd = self._usbfs(node.meta["busnum"], node.meta["devnum"])
            try:
                fcntl.ioctl(fd, USBDEVFS_RESET, 0)
            except OSError as e:
                raise TweakError(f"Reset failed: {e.strerror}")
            finally:
                os.close(fd)
            return f"Reset {node.name}"
        if key == "reauth":
            self._wr(os.path.join(p, "authorized"), "0")
            time.sleep(1)
            self._wr(os.path.join(p, "authorized"), "1")
            return f"Re-plugged {node.name}"
        if key == "suspend":
            self._wr(os.path.join(p, "power/control"), "auto")
            if os.path.exists(os.path.join(p, "power/autosuspend_delay_ms")):
                self._wr(os.path.join(p, "power/autosuspend_delay_ms"), "0")
            return f"{node.name} will suspend as soon as it is idle"
        if key == "wake":
            self._wr(os.path.join(p, "power/control"), "on")
            return f"{node.name} kept awake"
        if key == "remove":
            self._wr(os.path.join(p, "remove"), "1")
            return f"Removed {node.name}"
        if key in ("unbind_all", "reprobe_all"):
            done = []
            for i in sorted(os.listdir(self.usbdev)):
                if i.startswith(name + ":"):
                    ip = os.path.join(self.usbdev, i)
                    if key == "unbind_all" and os.path.exists(os.path.join(ip, "driver")):
                        self._wr(os.path.join(os.path.realpath(os.path.join(ip, "driver")),
                                              "unbind"), i)
                        done.append(i)
                    elif key == "reprobe_all":
                        self._wr(os.path.join(self.sys, "bus/usb/drivers_probe"), i)
                        done.append(i)
            return f"{'Unbound' if key == 'unbind_all' else 'Re-probed'}: {', '.join(done) or 'nothing'}"
        if key == "hub_cycle_all":
            ports = self._ports_of(None, name)
            for pn in ports:
                self._port_disable(pn, True)
            time.sleep(2)
            for pn in ports:
                self._port_disable(pn, False)
            return f"Power-cycled {len(ports)} ports on {name}"
        if key == "port_cycle":
            self._port_disable(node, True)
            time.sleep(2)
            self._port_disable(node, False)
            return f"Power-cycled {node.info.get('Port')}"
        if key == "port_off":
            self._port_disable(node, True)
            return f"{node.info.get('Port')} turned off"
        if key == "port_on":
            self._port_disable(node, False)
            return f"{node.info.get('Port')} turned on"
        if key in ("port_off_raw", "port_on_raw"):
            self._hub_port_power(node, key == "port_on_raw")
            return f"Hub port-power {'ON' if key == 'port_on_raw' else 'OFF'} sent to " \
                   f"{node.info.get('Port')}"
        if key == "iface_unbind":
            drv = os.path.join(p, "driver")
            if not os.path.exists(drv):
                raise TweakError("No driver is bound to this interface.")
            self._wr(os.path.join(os.path.realpath(drv), "unbind"), name)
            if self.simulate:
                os.unlink(drv)
            return f"Unbound driver from {name}"
        if key == "iface_reprobe":
            self._wr(os.path.join(self.sys, "bus/usb/drivers_probe"), name)
            return f"Re-probed {name}"
        if key == "ctrl_rebind":
            drv = os.path.realpath(os.path.join(p, "driver"))
            self._wr(os.path.join(drv, "unbind"), name)
            time.sleep(1.5)
            self._wr(os.path.join(drv, "bind"), name)
            return f"Restarted controller {name}"
        if key == "ctrl_reset":
            self._wr(os.path.join(p, "reset"), "1")
            return f"PCI reset issued to {name}"
        raise TweakError(f"Unknown action {key}")

    # ---- global ------------------------------------------------------------
    def global_settings(self):
        m = os.path.join(self.sys, "module")
        uc = os.path.join(m, "usbcore/parameters")
        us = os.path.join(m, "usb_storage/parameters")
        xh = os.path.join(m, "xhci_hcd/parameters")
        yn = dict(t="Y", f="N", truthy=("y", "1"))
        L = [
            self._setting(uc, "autosuspend", "usbcore: default autosuspend delay (s)", "int",
                          "Applies to devices plugged in from now on. -1 disables USB "
                          "autosuspend system-wide (most common fix for dropouts).",
                          lo=-1, hi=3600, key="usbcore.autosuspend"),
            self._setting(uc, "authorized_default", "usbcore: authorize new devices", "choice",
                          "Global lockdown for newly connected devices.",
                          choices=[("-1", "-1 - default (all except wireless)"),
                                   ("0", "0 - block all"), ("1", "1 - allow all"),
                                   ("2", "2 - internal only")], key="usbcore.authorized_default"),
            self._setting(uc, "usbfs_memory_mb", "usbfs: memory limit (MB)", "int",
                          "Buffer limit for user-space USB apps. Raise (e.g. 1000) for USB3 "
                          "cameras, SDRs and capture cards that report 'out of memory'.",
                          lo=0, hi=65535, key="usbcore.usbfs_memory_mb"),
            self._setting(uc, "initial_descriptor_timeout", "Enumeration descriptor timeout (ms)",
                          "int", "How long to wait for a new device's first descriptor. Raise "
                          "for slow devices that fail with 'device descriptor read error'.",
                          lo=0, hi=60000, key="usbcore.initial_descriptor_timeout"),
            self._setting(uc, "old_scheme_first", "Try old enumeration scheme first", "bool",
                          "Helps some older/cheap devices that fail to enumerate.",
                          key="usbcore.old_scheme_first", **yn),
            self._setting(uc, "use_both_schemes", "Retry with the other enumeration scheme", "bool",
                          "If the first scheme fails, try the other one.",
                          key="usbcore.use_both_schemes", **yn),
            self._setting(uc, "blinkenlights", "Blink hub port LEDs", "bool",
                          "Cycles port indicator LEDs on hubs that have them.",
                          key="usbcore.blinkenlights", **yn),
            self._setting(uc, "usbfs_snoop", "Log all usbfs traffic to kernel log", "bool",
                          "Debugging aid (very noisy).", key="usbcore.usbfs_snoop", **yn),
            self._setting(uc, "quirks", "usbcore: device quirks list", "text",
                          "VID:PID:flags entries, comma-separated. Example: 0bda:8153:k "
                          "(k = no LPM), n = delay init, g = delay after init, "
                          "b = no BOS descriptor.", key="usbcore.quirks"),
            self._setting(us, "delay_use", "usb-storage: settle delay (s)", "int",
                          "Seconds to wait before a new USB drive is used. Raise for slow "
                          "drives, lower to mount faster.", lo=0, hi=60,
                          key="usb_storage.delay_use"),
            self._setting(us, "quirks", "usb-storage: quirks", "text",
                          "VID:PID:flags. Common: u = disable UAS (fixes many USB3 "
                          "enclosure freezes), e.g. 152d:0578:u", key="usb_storage.quirks"),
            self._setting(xh, "link_quirk", "xHCI: link TRB quirk", "bool",
                          "Workaround for some early xHCI chips.", key="xhci_hcd.link_quirk", **yn),
            self._setting(xh, "quirks", "xHCI: quirks bitmask", "text",
                          "Advanced controller workarounds (see kernel xhci.h).",
                          key="xhci_hcd.quirks"),
        ]
        return [s for s in L if s]

    def apply_global(self, key, value):
        s = next((x for x in self.global_settings() if x.key == key), None)
        if not s:
            raise TweakError(f"{key} is not available")
        raw = self._encode(s, value)
        path = os.path.join(s.meta["base"], s.meta["attr"])
        self._wr(path, raw)
        return {"path": self._pretty(path), "raw": raw, "param": key, "kind": "global"}

    # ---- presets -----------------------------------------------------------
    def presets(self):
        return [
            ("perf", "Maximum performance / stop dropouts",
             "Keeps every device and controller awake, disables USB autosuspend and USB3 "
             "link power states. Fixes stutter, audio crackle and random disconnects."),
            ("saver", "Power saver (laptops)",
             "Lets idle devices suspend after 2 s (keyboards, mice and audio stay awake), "
             "allows idle controllers to power down."),
            ("hid_fix", "Fix laggy keyboard / mouse",
             "Forces keyboards, mice and other input devices to never suspend and disables "
             "their USB 2 LPM."),
            ("nowake", "No USB wake-ups",
             "Stops every USB device and controller from waking the PC from sleep."),
            ("wake_hid", "Wake only from keyboard / mouse",
             "Wake allowed for input devices and their controllers, disabled for everything else."),
            ("lockdown", "Lockdown: block new devices",
             "Devices already connected keep working; anything plugged in afterwards is "
             "blocked until you enable it in the Ports & Devices tab."),
            ("unlock", "Unlock: allow new devices", "Undo lockdown."),
            ("block_storage", "Block USB storage",
             "Disables the mass-storage function of every connected device (drives, "
             "phones in storage mode). Other functions keep working."),
            ("allow_storage", "Allow USB storage", "Re-enables mass-storage interfaces."),
            ("ports_on", "Turn every disabled port back on", "Re-enables all ports."),
        ]

    def run_preset(self, key, nodes):
        log = []

        def go(node, k, v):
            try:
                s = self.find_setting(node, k)
            except TweakError:
                return
            if not s.writable or s.value == v:
                return
            try:
                self.apply(node, k, v)
                log.append(f"✓ {node.name}: {s.label} → {v}")
            except TweakError as e:
                log.append(f"✗ {node.name}: {s.label}: {e}")

        def gglob(k, v):
            try:
                self.apply_global(k, v)
                log.append(f"✓ global {k} → {v}")
            except TweakError as e:
                log.append(f"✗ global {k}: {e}")

        devs = [n for n in nodes if n.kind in ("device", "hub", "roothub")]
        ctrls = [n for n in nodes if n.kind == "controller"]
        ports = [n for n in nodes if n.kind == "port"]
        ifs = [n for n in nodes if n.kind == "interface"]
        hidctrl = set()
        for n in devs:
            if "hid" in n.tags:
                cur = n
                byid = {x.id: x for x in nodes}
                while cur and cur.parent:
                    cur = byid.get(cur.parent)
                    if cur and cur.kind == "controller":
                        hidctrl.add(cur.id)
        if key == "perf":
            gglob("usbcore.autosuspend", -1)
            for n in devs:
                go(n, "power/control", "on")
            for n in ctrls:
                go(n, "power/control", "on")
            for n in ports:
                go(n, "usb3_lpm_permit", "0")
                go(n, "power/pm_qos_no_power_off", True)
        elif key == "saver":
            gglob("usbcore.autosuspend", 2)
            for n in devs:
                if n.tags & {"hid", "audio"}:
                    go(n, "power/control", "on")
                else:
                    go(n, "power/control", "auto")
                    go(n, "power/autosuspend_delay_ms", 2000)
            for n in ctrls:
                go(n, "power/control", "auto")
            for n in ports:
                go(n, "usb3_lpm_permit", "u1_u2")
        elif key == "hid_fix":
            for n in devs:
                if "hid" in n.tags:
                    go(n, "power/control", "on")
                    go(n, "power/usb2_hardware_lpm", False)
        elif key == "nowake":
            for n in devs:
                go(n, "power/wakeup", "disabled")
            for n in ctrls:
                go(n, "acpi_wake", False)
        elif key == "wake_hid":
            for n in devs:
                go(n, "power/wakeup", "enabled" if ("hid" in n.tags or n.kind != "device")
                   else "disabled")
            for n in ctrls:
                go(n, "acpi_wake", n.id in hidctrl)
                go(n, "power/wakeup", "enabled" if n.id in hidctrl else "disabled")
        elif key in ("lockdown", "unlock"):
            for n in devs:
                if n.kind == "roothub":
                    go(n, "authorized_default", "0" if key == "lockdown" else "1")
        elif key in ("block_storage", "allow_storage"):
            for n in ifs:
                if n.info.get("Class", "").startswith("Mass Storage"):
                    go(n, "authorized", key == "allow_storage")
        elif key == "ports_on":
            for n in ports:
                go(n, "disable", False)
        return log or ["Nothing needed changing."]

    # ---- persistence -------------------------------------------------------
    def match_key(self, node):
        return f"{node.meta.get('vid', '')}:{node.meta.get('pid', '')}@{node.id}"

    def persistence(self, journal):
        udev, script, mod, cmd = [], [], [], []
        for j in journal:
            r = j.get("result") or {}
            kind = r.get("kind")
            if kind in ("device", "hub") and r.get("vid"):
                udev.append(f'ACTION=="add", SUBSYSTEM=="usb", ENV{{DEVTYPE}}=="usb_device", '
                            f'ATTR{{idVendor}}=="{r["vid"]}", ATTR{{idProduct}}=="{r["pid"]}", '
                            f'ATTR{{{r["attr"]}}}="{r["raw"]}"')
            elif kind == "interface":
                udev.append(f'ACTION=="add", SUBSYSTEM=="usb", ENV{{DEVTYPE}}=="usb_interface", '
                            f'KERNEL=="{r["kname"]}", ATTR{{{r["attr"]}}}="{r["raw"]}"')
            elif kind == "acpi":
                want = r["raw"]
                script.append(f'grep -qE "^{r["acpi"]}\\s+\\S+\\s+\\*{"disabled" if want == "enabled" else "enabled"}" '
                              f'/proc/acpi/wakeup && echo {r["acpi"]} > /proc/acpi/wakeup')
            elif kind == "global":
                modname, param = r["param"].split(".", 1)
                script.append(f'echo "{r["raw"]}" > {r["path"]}')
                mod.append(f"options {modname} {param}={r['raw']}")
                cmd.append(f"{modname}.{param}={r['raw']}")
            elif r.get("path"):
                script.append(f'[ -e {r["path"]} ] && echo "{r["raw"]}" > {r["path"]}')
        files = {}
        files["99-usb-port-tweaker.rules"] = (
            "# Install:  sudo cp 99-usb-port-tweaker.rules /etc/udev/rules.d/ && "
            "sudo udevadm control --reload\n# Applied every time a matching device is plugged in.\n"
            + ("\n".join(dict.fromkeys(udev)) or "# (no per-device changes recorded)") + "\n")
        files["usb-port-tweaker.sh"] = (
            "#!/bin/sh\n# Re-applies port / controller / global USB tweaks.\n"
            "# Install:  sudo install -m 755 usb-port-tweaker.sh /usr/local/sbin/\n"
            + ("\n".join(dict.fromkeys(script)) or "# (no port/controller/global changes recorded)")
            + "\nexit 0\n")
        files["usb-port-tweaker.service"] = (
            "# Install:  sudo cp usb-port-tweaker.service /etc/systemd/system/ && "
            "sudo systemctl enable --now usb-port-tweaker.service\n"
            "[Unit]\nDescription=Apply USB Port Tweaker settings\nAfter=systemd-udev-settle.service "
            "suspend.target hibernate.target\n\n[Service]\nType=oneshot\n"
            "ExecStart=/usr/local/sbin/usb-port-tweaker.sh\n\n[Install]\n"
            "WantedBy=multi-user.target suspend.target hibernate.target\n")
        files["usb-port-tweaker.conf (modprobe.d)"] = (
            "# Install:  sudo cp this /etc/modprobe.d/usb-port-tweaker.conf\n"
            "# If usbcore is built into your kernel (most distros), add these to the kernel\n"
            "# command line instead (GRUB_CMDLINE_LINUX in /etc/default/grub):\n#   "
            + (" ".join(dict.fromkeys(cmd)) or "(none)") + "\n"
            + ("\n".join(dict.fromkeys(mod)) or "# (no module parameter changes recorded)") + "\n")
        return files

    def limitations(self):
        return ("Changes made here are live and are lost at reboot unless you use "
                "File > Make changes permanent. Port power switching only cuts VBUS on "
                "boards/hubs that support per-port power; many motherboards gang ports, "
                "so 'disable' then only stops data.")


# ---------------------------------------------------------------------------
# Windows backend (PnP + power + registry)
# ---------------------------------------------------------------------------

USB_SUB = "2a737441-1930-4402-8d77-b2bebba308a3"
PC_SETTINGS = {
    "ss": ("48e6b7a6-50f5-4782-a5d4-53bb8f07e226", "USB selective suspend",
           [(0, "Disabled"), (1, "Enabled")]),
    "lpm": ("d4e98f31-5ffe-4ce1-be31-1b38b384c009", "USB 3 Link Power Management",
            [(0, "Off"), (1, "Minimum power savings"), (2, "Moderate power savings"),
             (3, "Maximum power savings")]),
    "hubto": ("0853a681-27c8-4100-a2fd-82013e970683", "USB hub selective suspend timeout (ms)",
              None),
}


class WindowsBackend(Backend):
    name = "Windows (PnP)"

    def __init__(self):
        import winreg  # noqa
        self.winreg = winreg

    def is_admin(self):
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    @staticmethod
    def _q(s):
        return "'" + str(s).replace("'", "''") + "'"

    def _ps(self, script, timeout=90):
        full = ("$ErrorActionPreference='Stop';"
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script)
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                "-ExecutionPolicy", "Bypass", "-Command", full],
                               capture_output=True, text=True, encoding="utf-8",
                               stdin=subprocess.DEVNULL,
                               errors="replace", timeout=timeout, creationflags=0x08000000)
        except subprocess.TimeoutExpired:
            raise TweakError("PowerShell timed out")
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip().splitlines()
            raise TweakError(msg[0] if msg else "PowerShell command failed")
        return r.stdout

    def _run(self, args):
        r = subprocess.run(args, capture_output=True, text=True, errors="replace",
                           stdin=subprocess.DEVNULL, creationflags=0x08000000)
        if r.returncode != 0:
            raise TweakError((r.stdout + r.stderr).strip() or f"{args[0]} failed")
        return r.stdout

    SCAN = r"""
$ErrorActionPreference='SilentlyContinue'
$devs = @(Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -match '^(USB|USB4|USBSTOR|HID)\\' -or $_.Class -eq 'USB' })
$keys = 'DEVPKEY_Device_Parent','DEVPKEY_Device_LocationInfo','DEVPKEY_Device_Manufacturer','DEVPKEY_Device_Service','DEVPKEY_Device_DriverVersion','DEVPKEY_Device_BusReportedDeviceDesc','DEVPKEY_Device_LocationPaths'
$props = @()
if ($devs.Count -gt 0) { $props = @(Get-PnpDeviceProperty -InstanceId @($devs.InstanceId) -KeyName $keys | ForEach-Object { [pscustomobject]@{I=$_.InstanceId;K=$_.KeyName;D=(@($_.Data) -join '; ')} }) }
$pe = @(Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceEnable | ForEach-Object { [pscustomobject]@{N=$_.InstanceName;E=$_.Enable} })
$we = @(Get-CimInstance -Namespace root\wmi -ClassName MSPower_DeviceWakeEnable | ForEach-Object { [pscustomobject]@{N=$_.InstanceName;E=$_.Enable} })
[pscustomobject]@{devs=@($devs | ForEach-Object { [pscustomobject]@{I=$_.InstanceId;N=$_.FriendlyName;S="$($_.Status)";C=$_.Class;P="$($_.ConfigManagerErrorCode)"} }); props=$props; pe=$pe; we=$we} | ConvertTo-Json -Depth 4 -Compress
"""

    def scan(self):
        out = (self._ps(self.SCAN, timeout=180) or "").lstrip("\ufeff").strip()
        try:
            data = json.loads(out or "{}")
        except ValueError:
            raise TweakError("Could not read the device list from PowerShell.")
        props = {}
        for p in data.get("props") or []:
            props.setdefault(p["I"].upper(), {})[p["K"]] = p.get("D") or ""

        def wmimap(lst):
            out = {}
            for x in lst or []:
                out[re.sub(r"_\d+$", "", x["N"]).upper()] = bool(x["E"])
            return out
        pe, we = wmimap(data.get("pe")), wmimap(data.get("we"))
        nodes = {}
        for d in data.get("devs") or []:
            iid = d["I"]
            u = iid.upper()
            pr = props.get(u, {})
            svc = (pr.get("DEVPKEY_Device_Service") or "").lower()
            name = d.get("N") or pr.get("DEVPKEY_Device_BusReportedDeviceDesc") or iid
            if u.startswith("PCI\\") or "host controller" in name.lower():
                kind = "controller"
            elif "ROOT_HUB" in u:
                kind = "roothub"
            elif svc in ("usbhub", "usbhub3") or (d.get("C") == "USB" and "hub" in name.lower()):
                kind = "hub"
            elif u.startswith("USB\\") or u.startswith("USB4\\"):
                kind = "device"
            else:
                kind = "interface"
            loc = pr.get("DEVPKEY_Device_LocationInfo", "")
            m = re.search(r"Port_#0*(\d+)", loc)
            label = name + (f"   (port {m.group(1)})" if m and kind in ("device", "hub") else "")
            disabled = str(d.get("P")) in ("22", "CM_PROB_DISABLED")
            status = "disabled" if disabled else (d.get("S") or "").lower()
            n = Node(iid, pr.get("DEVPKEY_Device_Parent") or None, kind, label, status=status,
                     path=iid, order=[{"controller": 0, "roothub": 1, "hub": 2}.get(kind, 3)]
                     + natkey(loc or iid))
            n.style = "blocked" if disabled else ("error" if status == "error" else "")
            cls = d.get("C") or ""
            if cls in ("HIDClass", "Keyboard", "Mouse"):
                n.tags.add("hid")
            if svc in ("usbstor", "uaspstor") or cls == "DiskDrive":
                n.tags.add("storage")
            n.info.update({
                "Name": name, "Instance ID": iid, "Class": cls, "Status": d.get("S") or "",
                "Problem code": d.get("P") or "0", "Driver service": svc,
                "Manufacturer": pr.get("DEVPKEY_Device_Manufacturer", ""),
                "Driver version": pr.get("DEVPKEY_Device_DriverVersion", ""),
                "Location": loc, "Location path": pr.get("DEVPKEY_Device_LocationPaths", ""),
                "Parent": pr.get("DEVPKEY_Device_Parent", ""),
            })
            mv = re.search(r"VID_([0-9A-F]{4})&PID_([0-9A-F]{4})", u)
            if mv:
                n.info["VID:PID"] = f"{mv.group(1).lower()}:{mv.group(2).lower()}"
            n.meta["iid"] = iid
            S = [Setting("enabled", "Device enabled", "bool", not disabled,
                         help="Disable/enable the device in Device Manager. Disabling a hub or "
                              "controller disables everything plugged into it.",
                         warn={False: "The device (and anything connected through it) will "
                                      "stop working until re-enabled."})]
            if u in pe:
                S.append(Setting("allow_off", "Allow Windows to turn off this device to save power",
                                 "bool", pe[u], help="Untick to stop USB devices/hubs "
                                 "disconnecting or lagging after idle (classic fix for "
                                 "'USB device not recognized' after sleep)."))
            if u in we:
                S.append(Setting("wake", "Allow this device to wake the computer", "bool", we[u],
                                 help="Lets key presses / mouse moves wake the PC."))
            if kind in ("device", "hub", "roothub"):
                for rk, lbl, hlp in [
                    ("EnhancedPowerManagementEnabled", "Enhanced power management (registry)",
                     "Driver-level selective suspend for this device. 0 stops it suspending."),
                    ("SelectiveSuspendEnabled", "Selective suspend enabled (registry)",
                     "Some drivers read this value; 0 disables selective suspend."),
                    ("AllowIdleIrpInD3", "Allow idle in D3 (registry)",
                     "Lets the device idle in its lowest power state."),
                ]:
                    v = self._reg_get(iid, rk)
                    S.append(Setting("reg:" + rk, lbl, "bool", bool(v) if v is not None else False,
                                     help=hlp + (" (not set yet - will be created)" if v is None
                                                 else "") + " Takes effect after the device "
                                     "restarts."))
            n.settings = S
            n.actions = [
                Action("restart", "Restart device", "Restarts the device's driver stack "
                       "(pnputil /restart-device) - a software re-plug.",
                       danger="The device will disconnect briefly.", disruptive=True),
                Action("cycle", "Disable + re-enable", "Disables the device for 2 s then "
                       "enables it again.", danger="The device will disconnect briefly.",
                       disruptive=True),
                Action("remove", "Uninstall device (rescan brings it back)",
                       "Removes the device node; 'Scan for hardware changes' re-detects it with "
                       "fresh settings.", danger="The device will disappear until a rescan.",
                       disruptive=True),
                Action("rescan", "Scan for hardware changes", "Re-detects all devices."),
            ]
            nodes[iid] = n
        # parents not in our set -> roots
        ids_upper = {k.upper(): k for k in nodes}
        for n in nodes.values():
            if n.parent:
                n.parent = ids_upper.get(n.parent.upper())
        return sorted(nodes.values(), key=lambda x: x.order)

    def _reg_path(self, iid):
        return rf"SYSTEM\CurrentControlSet\Enum\{iid}\Device Parameters"

    def _reg_get(self, iid, name):
        try:
            with self.winreg.OpenKey(self.winreg.HKEY_LOCAL_MACHINE, self._reg_path(iid)) as k:
                v, t = self.winreg.QueryValueEx(k, name)
                if isinstance(v, bytes):
                    v = int.from_bytes(v[:4].ljust(4, b"\0"), "little")
                return int(v)
        except (OSError, ValueError, TypeError):
            return None

    def _reg_set(self, root, path, name, value):
        wr = self.winreg
        try:
            with wr.CreateKeyEx(root, path, 0, wr.KEY_SET_VALUE) as k:
                wr.SetValueEx(k, name, 0, wr.REG_DWORD, int(value))
        except PermissionError:
            raise TweakError("Access denied writing the registry - run as administrator.")
        except OSError as e:
            raise TweakError(f"Registry write failed: {e}")

    def _reg_read(self, root, path, name, default=None):
        try:
            with self.winreg.OpenKey(root, path) as k:
                return self.winreg.QueryValueEx(k, name)[0]
        except OSError:
            return default

    def apply(self, node, key, value):
        iid = node.meta["iid"]
        if key == "enabled":
            cmd = "Enable-PnpDevice" if value else "Disable-PnpDevice"
            self._ps(f"{cmd} -InstanceId {self._q(iid)} -Confirm:$false")
        elif key in ("allow_off", "wake"):
            cls = "MSPower_DeviceEnable" if key == "allow_off" else "MSPower_DeviceWakeEnable"
            self._ps(
                f"$id={self._q(iid.upper() + '_')};"
                f"$i=@(Get-CimInstance -Namespace root\\wmi -ClassName {cls} | Where-Object "
                "{ $_.InstanceName.ToUpper().StartsWith($id) });"
                "if($i.Count -eq 0){throw 'Setting not available for this device'};"
                f"$i | ForEach-Object {{ Set-CimInstance -InputObject $_ -Property @{{Enable=${'true' if value else 'false'}}} }}")
        elif key.startswith("reg:"):
            self._reg_set(self.winreg.HKEY_LOCAL_MACHINE, self._reg_path(iid), key[4:],
                          1 if value else 0)
        else:
            raise TweakError(f"Unknown setting {key}")
        return {"kind": node.kind, "iid": iid, "key": key, "raw": value}

    def action(self, node, key):
        iid = node.meta["iid"]
        if key == "restart":
            self._run(["pnputil", "/restart-device", iid])
            return f"Restarted {node.name}"
        if key == "cycle":
            self._ps(f"Disable-PnpDevice -InstanceId {self._q(iid)} -Confirm:$false")
            time.sleep(2)
            self._ps(f"Enable-PnpDevice -InstanceId {self._q(iid)} -Confirm:$false")
            return f"Cycled {node.name}"
        if key == "remove":
            self._run(["pnputil", "/remove-device", iid])
            return f"Removed {node.name}"
        if key == "rescan":
            self._run(["pnputil", "/scan-devices"])
            return "Hardware rescan complete"
        raise TweakError(f"Unknown action {key}")

    def _pc_get(self, guid):
        try:
            out = self._run(["powercfg", "/q", "SCHEME_CURRENT", USB_SUB, guid])
        except (TweakError, OSError):
            return None
        vals = re.findall(r":\s*0x([0-9a-fA-F]+)\s*$", out, flags=re.M)
        if len(vals) < 2:
            return None
        return int(vals[-2], 16), int(vals[-1], 16)

    def global_settings(self):
        wr = self.winreg
        L = []
        for code, (guid, label, choices) in PC_SETTINGS.items():
            cur = self._pc_get(guid)
            if cur is None:
                continue
            for idx, mode in ((0, "plugged in"), (1, "on battery")):
                if choices:
                    L.append(Setting(f"pc:{code}:{idx}", f"{label} ({mode})", "choice", cur[idx],
                                     choices=choices, help="Windows power plan setting for the "
                                     "active plan."))
                else:
                    L.append(Setting(f"pc:{code}:{idx}", f"{label} ({mode})", "int", cur[idx],
                                     lo=0, hi=100000, help="Windows power plan setting."))
        usbstor = self._reg_read(wr.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\USBSTOR",
                                 "Start", 3)
        L.append(Setting("usbstor", "Allow USB mass storage devices", "bool", usbstor != 4,
                         help="Off blocks USB drives from loading (Start=4). Already-connected "
                              "drives keep working until unplugged."))
        wp = self._reg_read(wr.HKEY_LOCAL_MACHINE,
                            r"SYSTEM\CurrentControlSet\Control\StorageDevicePolicies",
                            "WriteProtect", 0)
        L.append(Setting("writeprotect", "Write-protect USB drives", "bool", wp == 1,
                         help="Makes USB drives read-only. Re-plug drives to take effect."))
        dss = self._reg_read(wr.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\USB",
                             "DisableSelectiveSuspend", 0)
        L.append(Setting("dss", "Globally disable selective suspend (driver)", "bool", dss == 1,
                         help="Driver-level switch independent of the power plan. Reboot "
                              "required."))
        ne = self._reg_read(wr.HKEY_CURRENT_USER, r"Software\Microsoft\Shell\USB",
                            "NotifyOnUsbErrors", 1)
        L.append(Setting("notify", "Notify me about USB problems", "bool", ne != 0,
                         help="Windows pop-ups for USB errors."))
        nw = self._reg_read(wr.HKEY_CURRENT_USER, r"Software\Microsoft\Shell\USB",
                            "NotifyOnWeakCharger", 1)
        L.append(Setting("weak", "Notify about slow USB chargers", "bool", nw != 0,
                         help="Pop-up when a device charges slowly."))
        return L

    def apply_global(self, key, value):
        wr = self.winreg
        if key.startswith("pc:"):
            _, code, idx = key.split(":")
            guid = PC_SETTINGS[code][0]
            verb = "/setacvalueindex" if idx == "0" else "/setdcvalueindex"
            self._run(["powercfg", verb, "SCHEME_CURRENT", USB_SUB, guid, str(int(value))])
            self._run(["powercfg", "/setactive", "SCHEME_CURRENT"])
        elif key == "usbstor":
            self._reg_set(wr.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\USBSTOR",
                          "Start", 3 if value else 4)
        elif key == "writeprotect":
            self._reg_set(wr.HKEY_LOCAL_MACHINE,
                          r"SYSTEM\CurrentControlSet\Control\StorageDevicePolicies",
                          "WriteProtect", 1 if value else 0)
        elif key == "dss":
            self._reg_set(wr.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\USB",
                          "DisableSelectiveSuspend", 1 if value else 0)
        elif key in ("notify", "weak"):
            self._reg_set(wr.HKEY_CURRENT_USER, r"Software\Microsoft\Shell\USB",
                          "NotifyOnUsbErrors" if key == "notify" else "NotifyOnWeakCharger",
                          1 if value else 0)
        else:
            raise TweakError(f"Unknown setting {key}")
        return {"kind": "global", "key": key, "raw": value}

    def presets(self):
        return [
            ("perf", "Maximum performance / stop dropouts",
             "Selective suspend and USB 3 LPM off in the power plan, and Windows is no "
             "longer allowed to power off any USB device or hub."),
            ("saver", "Power saver (laptops)",
             "Selective suspend on, moderate USB 3 LPM, power-off allowed."),
            ("nowake", "No USB wake-ups", "No USB device may wake the PC."),
            ("wake_hid", "Wake only from keyboard / mouse",
             "Wake allowed for input devices only."),
            ("block_storage", "Block USB storage", "Prevents USB drives from loading."),
            ("allow_storage", "Allow USB storage", "Undo the block."),
            ("unhide", "Show hidden USB options in Power Options",
             "Makes the USB settings visible in Control Panel > Power Options."),
        ]

    def run_preset(self, key, nodes):
        log = []

        def go(n, k, v):
            s = next((x for x in n.settings if x.key == k), None)
            if not s or s.value == v:
                return
            try:
                self.apply(n, k, v)
                log.append(f"✓ {n.name}: {s.label} → {v}")
            except TweakError as e:
                log.append(f"✗ {n.name}: {e}")

        def g(k, v):
            try:
                self.apply_global(k, v)
                log.append(f"✓ {k} → {v}")
            except TweakError as e:
                log.append(f"✗ {k}: {e}")
        if key in ("perf", "saver"):
            perf = key == "perf"
            for i in (0, 1):
                g(f"pc:ss:{i}", 0 if perf else 1)
                g(f"pc:lpm:{i}", 0 if perf else 2)
            for n in nodes:
                go(n, "allow_off", not perf)
        elif key == "nowake":
            for n in nodes:
                go(n, "wake", False)
        elif key == "wake_hid":
            for n in nodes:
                go(n, "wake", "hid" in n.tags)
        elif key in ("block_storage", "allow_storage"):
            g("usbstor", key == "allow_storage")
        elif key == "unhide":
            for guid, *_ in PC_SETTINGS.values():
                try:
                    self._run(["powercfg", "-attributes", USB_SUB, guid, "-ATTRIB_HIDE"])
                    log.append(f"✓ unhid {guid}")
                except TweakError as e:
                    log.append(f"✗ {guid}: {e}")
        return log or ["Nothing needed changing."]

    def match_key(self, node):
        return node.info.get("VID:PID", "") + "@" + node.id

    def persistence(self, journal):
        return {"README.txt": "On Windows every change made by this program is already "
                              "permanent (stored in the registry / power plan / Device "
                              "Manager). Nothing else to install."}

    def limitations(self):
        return ("Windows does not expose per-port power switching to applications; use "
                "'Disable + re-enable' or disable the hub/controller instead. Speed and "
                "voltage settings live in your BIOS/UEFI.")


# ---------------------------------------------------------------------------
# Demo machine (fake sysfs tree driven by the real Linux backend)
# ---------------------------------------------------------------------------

def build_demo_root():
    root = tempfile.mkdtemp(prefix="usb-tweaker-demo-")
    sysd = os.path.join(root, "sys")
    proc = os.path.join(root, "proc")
    dev = os.path.join(root, "dev")

    def mk(path, files):
        os.makedirs(path, exist_ok=True)
        for k, v in files.items():
            fp = os.path.join(path, k)
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            with open(fp, "w") as f:
                f.write(str(v) + "\n")
    devlinks = os.path.join(sysd, "bus/usb/devices")
    os.makedirs(devlinks)
    for d in ("usbhid", "hub", "usb-storage", "uas", "uvcvideo", "snd-usb-audio", "btusb",
              "r8152", "xpad", "usbfs"):
        os.makedirs(os.path.join(sysd, "bus/usb/drivers", d))
        for f in ("bind", "unbind"):
            open(os.path.join(sysd, "bus/usb/drivers", d, f), "w").close()
    open(os.path.join(sysd, "bus/usb/drivers_probe"), "w").close()
    for d in ("xhci_hcd",):
        os.makedirs(os.path.join(sysd, "bus/pci/drivers", d))
        for f in ("bind", "unbind"):
            open(os.path.join(sysd, "bus/pci/drivers", d, f), "w").close()

    def link(name, real):
        os.symlink(real, os.path.join(devlinks, name))

    pm = lambda ctl="on", st="active": {
        "power/control": ctl, "power/runtime_status": st, "power/autosuspend_delay_ms": 2000,
        "power/wakeup": "disabled", "power/persist": 1, "power/runtime_active_time": 812345,
        "power/runtime_suspended_time": 0 if st == "active" else 51234,
        "power/connected_duration": 9123456}

    controllers = {}

    def controller(addr, vendor, device, label):
        p = os.path.join(sysd, "devices/pci0000:00", addr)
        mk(p, {"class": "0x0c0330", "vendor": vendor, "device": device, "irq": 128,
               "power/control": "on", "power/runtime_status": "active",
               "power/wakeup": "enabled", "d3cold_allowed": 1, "label": label, "reset": ""})
        os.symlink(os.path.join(sysd, "bus/pci/drivers/xhci_hcd"), os.path.join(p, "driver"))
        controllers[addr] = p
        return p

    def device(parent_path, name, files, ifaces=(), nports=0, ptype="hotplug"):
        p = os.path.join(parent_path, name)
        base = {"authorized": 1, "avoid_reset_quirk": 0, "bConfigurationValue": 1,
                "bNumConfigurations": 1, "removable": "removable", "quirks": "0x0",
                "remove": "", "rx_lanes": 1, "tx_lanes": 1, "ltm_capable": "no"}
        base.update(pm())
        base.update(files)
        mk(p, base)
        link(name, p)
        for i, (num, cls, sub, proto, drv, desc) in enumerate(ifaces):
            ifn = f"{name if not name.startswith('usb') else name[3:] + '-0'}:1.{num}"
            ip = os.path.join(p, ifn)
            mk(ip, {"bInterfaceClass": cls, "bInterfaceSubClass": sub,
                    "bInterfaceProtocol": proto, "bNumEndpoints": 1, "authorized": 1,
                    "interface": desc, "modalias": f"usb:v{files.get('idVendor', '0000')}"
                    f"p{files.get('idProduct', '0000')}ic{cls}isc{sub}ip{proto}"})
            link(ifn, ip)
            if drv:
                os.symlink(os.path.join(sysd, "bus/usb/drivers", drv), os.path.join(ip, "driver"))
            if cls == "09" and nports:
                for n in range(1, nports + 1):
                    ct = ptype(n) if callable(ptype) else ptype
                    mk(os.path.join(ip, f"{name}-port{n}"),
                       {"connect_type": ct, "disable": 0, "early_stop": "no",
                        "quirks": "00000000", "over_current_count": 0,
                        "location": hex(0x100 + n), "state": "",
                        "usb3_lpm_permit": "u1_u2" if files.get("speed", "480") in
                        ("5000", "10000", "20000") else "",
                        "power/pm_qos_no_power_off": 1})
                    sp = os.path.join(ip, f"{name}-port{n}")
                    if not files.get("speed", "480") in ("5000", "10000", "20000"):
                        os.remove(os.path.join(sp, "usb3_lpm_permit"))
        return p

    def roothub(ctrl, bus, ver, speed, nports, ptypes):
        return device(ctrl, f"usb{bus}", {
            "idVendor": "1d6b", "idProduct": "0003" if speed != "480" else "0002",
            "product": "xHCI Host Controller", "manufacturer": "Linux 6.8.0 xhci-hcd",
            "speed": speed, "version": ver, "bDeviceClass": "09", "maxchild": nports,
            "bMaxPower": "0mA", "busnum": bus, "devnum": 1, "authorized_default": 1,
            "interface_authorized_default": 1, "power/wakeup": "enabled"},
            ifaces=[(0, "09", "00", "00", "hub", "")], nports=nports, ptype=ptypes)

    hid = lambda kb: [(0, "03", "01", "01" if kb else "02", "usbhid",
                       "Keyboard" if kb else "Mouse")]
    c1 = controller("0000:00:14.0", "0x8086", "0x7ae0",
                    "Intel Alder Lake-S PCH USB 3.2 Gen 2x2 XHCI Host Controller")
    c2 = controller("0000:05:00.0", "0x1b21", "0x3241",
                    "ASMedia ASM3241 USB 3.2 Gen 2x2 Host Controller")

    pt1 = lambda n: "hardwired" if n == 14 else ("not used" if n in (11, 12) else "hotplug")
    u1 = roothub(c1, 1, " 2.00", "480", 14, pt1)
    u2 = roothub(c1, 2, " 3.20", "20000", 8, lambda n: "not used" if n > 6 else "hotplug")
    u3 = roothub(c2, 3, " 2.00", "480", 2, "hotplug")
    u4 = roothub(c2, 4, " 3.20", "20000", 2, "hotplug")

    def dev_files(bus, devnum, vid, pid, prod, manu, speed, cls, maxp, ver="2.00", **kw):
        d = {"idVendor": vid, "idProduct": pid, "product": prod, "manufacturer": manu,
             "speed": speed, "version": " " + ver, "bDeviceClass": cls, "bMaxPower": maxp,
             "busnum": bus, "devnum": devnum, "serial": kw.pop("serial", "")}
        if speed == "480":
            d.update({"power/usb2_hardware_lpm": "enabled", "power/usb2_lpm_l1_timeout": 0,
                      "power/usb2_lpm_besl": 4})
        if speed in ("5000", "10000", "20000"):
            d.update({"power/usb3_hardware_lpm_u1": "enabled",
                      "power/usb3_hardware_lpm_u2": "enabled"})
        d.update(kw)
        return d

    hub_root = os.path.join(u1, "1-0:1.0")
    device(u1, "1-3", dev_files(1, 3, "046d", "c52b", "USB Receiver", "Logitech", "12", "00",
                                "98mA", **{"power/wakeup": "enabled"}),
           ifaces=[(0, "03", "01", "01", "usbhid", ""), (1, "03", "01", "02", "usbhid", ""),
                   (2, "03", "00", "00", "usbhid", "")])
    device(u1, "1-4", dev_files(1, 4, "04d9", "a0f8", "USB Gaming Keyboard", "Holtek", "12",
                                "00", "100mA", **{"power/wakeup": "enabled"}), ifaces=hid(True))
    hub = device(u1, "1-7", dev_files(1, 5, "05e3", "0610", "USB2.1 Hub", "GenesysLogic",
                                      "480", "09", "100mA", ver="2.10", maxchild=4),
                 ifaces=[(0, "09", "00", "02", "hub", "")], nports=4)
    device(hub, "1-7.1", dev_files(1, 6, "046d", "085e", "Logitech BRIO", "Logitech", "480",
                                   "ef", "500mA", serial="A1B2C3D4"),
           ifaces=[(0, "0e", "01", "00", "uvcvideo", "BRIO Video"),
                   (1, "0e", "02", "00", "uvcvideo", ""),
                   (2, "01", "01", "00", "snd-usb-audio", "BRIO Audio"),
                   (3, "01", "02", "00", "snd-usb-audio", "")])
    device(hub, "1-7.3", dev_files(1, 7, "1532", "0084", "Razer DeathAdder V2", "Razer",
                                   "12", "00", "100mA", **{"power/control": "auto",
                                                          "power/runtime_status": "active"}),
           ifaces=hid(False))
    device(u1, "1-14", dev_files(1, 8, "8087", "0033", "AX211 Bluetooth", "Intel Corp.", "12",
                                 "e0", "100mA", removable="fixed"),
           ifaces=[(0, "e0", "01", "01", "btusb", ""), (1, "e0", "01", "01", "btusb", "")])
    device(u2, "2-2", dev_files(2, 2, "0781", "5581", "Ultra", "SanDisk", "5000", "00",
                                "896mA", ver="3.20", serial="4C530001230715117553"),
           ifaces=[(0, "08", "06", "62", "uas", "")])
    h3 = device(u2, "2-4", dev_files(2, 3, "05e3", "0626", "USB3.1 Hub", "GenesysLogic",
                                     "5000", "09", "0mA", ver="3.20", maxchild=4),
                ifaces=[(0, "09", "00", "03", "hub", "")], nports=4)
    device(h3, "2-4.2", dev_files(2, 4, "0bda", "8153", "USB 10/100/1000 LAN", "Realtek",
                                  "5000", "00", "288mA", ver="3.00",
                                  **{"power/control": "auto"}),
           ifaces=[(0, "ff", "ff", "00", "r8152", "")])
    device(u3, "3-1", dev_files(3, 2, "045e", "0b12", "Controller", "Microsoft", "12", "ff",
                                "500mA"),
           ifaces=[(0, "ff", "47", "d0", "xpad", "")])
    device(u4, "4-1", dev_files(4, 2, "04e8", "4001", "PSSD T7", "Samsung", "10000", "00",
                                "896mA", ver="3.20", serial="S5SXNS0R123456"),
           ifaces=[(0, "08", "06", "62", "uas", "")])
    # USB2/USB3 companion port links
    for n in range(1, 7):
        a = os.path.join(u1, "1-0:1.0", f"usb1-port{n}")
        b = os.path.join(u2, "2-0:1.0", f"usb2-port{n}")
        os.symlink(b, os.path.join(a, "peer"))
        os.symlink(a, os.path.join(b, "peer"))
    _ = hub_root

    mk(os.path.join(sysd, "module/usbcore/parameters"), {
        "autosuspend": 2, "authorized_default": -1, "usbfs_memory_mb": 16,
        "initial_descriptor_timeout": 5000, "old_scheme_first": "N", "use_both_schemes": "Y",
        "blinkenlights": "N", "usbfs_snoop": "N", "quirks": ""})
    mk(os.path.join(sysd, "module/usb_storage/parameters"), {"delay_use": 1, "quirks": ""})
    mk(os.path.join(sysd, "module/xhci_hcd/parameters"), {"link_quirk": "Y", "quirks": 0})
    mk(proc, {"acpi/wakeup": "Device\tS-state\t  Status   Sysfs node\n"
                             "XHC\t  S3\t*enabled   pci:0000:00:14.0\n"
                             "RP05\t  S4\t*disabled  pci:0000:00:1c.4\n"
                             "PTXH\t  S4\t*enabled   pci:0000:05:00.0"})
    os.makedirs(dev)
    return sysd, dev, proc


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

def run_gui(backend):
    if os.name == "nt":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
    import tkinter.font as tkfont

    ICON = {"controller": "▣", "roothub": "◆", "hub": "◇", "port": "○",
            "device": "●", "interface": "·"}
    KIND = {"controller": "Controller", "roothub": "Root hub", "hub": "Hub", "port": "Port",
            "device": "Device", "interface": "Interface"}
    MONO = ("Consolas", 10) if os.name == "nt" else ("TkFixedFont", 10)
    C = {"bg": "#f4f5f7", "panel": "#ffffff", "accent": "#2f6fdb", "muted": "#6b7280",
         "danger": "#c62828", "ok": "#2e7d32", "warn": "#b26a00", "line": "#dde1e7"}

    class SettingsForm(ttk.Frame):
        def __init__(self, master):
            super().__init__(master, style="Panel.TFrame")
            self.canvas = tk.Canvas(self, highlightthickness=0, bd=0, bg=C["panel"])
            self.vsb = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview)
            self.inner = ttk.Frame(self.canvas, style="Panel.TFrame", padding=(14, 6))
            self.win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
            self.canvas.configure(yscrollcommand=self.vsb.set)
            self.inner.bind("<Configure>", lambda e: self.canvas.configure(
                scrollregion=self.canvas.bbox("all")))
            self.canvas.bind("<Configure>", self._resize)
            self.canvas.pack(side="left", fill="both", expand=True)
            self.vsb.pack(side="right", fill="y")
            self.rows = {}
            self.helps = []
            for w in (self.canvas, self.inner):
                w.bind("<Enter>", self._bind_wheel)
                w.bind("<Leave>", self._unbind_wheel)

        def _resize(self, e):
            self.canvas.itemconfigure(self.win, width=e.width)
            for h in self.helps:
                h.configure(wraplength=max(250, e.width - 60))

        def _wheel(self, e):
            if e.num == 4:
                self.canvas.yview_scroll(-2, "units")
            elif e.num == 5:
                self.canvas.yview_scroll(2, "units")
            else:
                self.canvas.yview_scroll(int(-e.delta / 40) or (-1 if e.delta > 0 else 1), "units")

        def _bind_wheel(self, _):
            for s in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.canvas.bind_all(s, self._wheel)

        def _unbind_wheel(self, _):
            for s in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.canvas.unbind_all(s)

        def load(self, settings, editable, empty="No adjustable settings for this item."):
            for w in self.inner.winfo_children():
                w.destroy()
            self.rows, self.helps = {}, []
            self.canvas.yview_moveto(0)
            if not settings:
                ttk.Label(self.inner, text=empty, style="Muted.TLabel").grid(
                    row=0, column=0, sticky="w", pady=10)
                return
            for i, s in enumerate(settings):
                r = i * 2
                ttk.Label(self.inner, text=s.label, style="Bold.TLabel").grid(
                    row=r, column=0, sticky="w", pady=(12, 0))
                on = editable and s.writable
                st = "normal" if on else "disabled"
                if s.kind == "bool":
                    var = tk.BooleanVar(value=bool(s.value))
                    w = ttk.Checkbutton(self.inner, variable=var, state=st,
                                        style="Panel.TCheckbutton")
                elif s.kind == "choice":
                    labels = [l for _, l in s.choices]
                    cur = next((l for v, l in s.choices if str(v) == str(s.value)), str(s.value))
                    var = tk.StringVar(value=cur)
                    w = ttk.Combobox(self.inner, textvariable=var, values=labels, width=34,
                                     state="readonly" if on else "disabled")
                elif s.kind == "int":
                    var = tk.StringVar(value="" if s.value is None else str(s.value))
                    w = ttk.Spinbox(self.inner, textvariable=var, width=14, state=st,
                                    from_=s.lo if s.lo is not None else -2 ** 31,
                                    to=s.hi if s.hi is not None else 2 ** 31)
                else:
                    var = tk.StringVar(value="" if s.value is None else str(s.value))
                    w = ttk.Entry(self.inner, textvariable=var, width=36, state=st)
                w.grid(row=r, column=1, sticky="w", padx=(16, 0), pady=(12, 0))
                hint = s.help + ("" if s.writable else "  [read-only]")
                h = ttk.Label(self.inner, text=hint, style="Help.TLabel", wraplength=520,
                              justify="left")
                h.grid(row=r + 1, column=0, columnspan=2, sticky="w")
                self.helps.append(h)
                self.rows[s.key] = (s, var)
            self.inner.columnconfigure(1, weight=1)

        def changes(self):
            out = []
            for s, var in self.rows.values():
                if not s.writable:
                    continue
                if s.kind == "bool":
                    v = bool(var.get())
                elif s.kind == "choice":
                    lab = var.get()
                    v = next((val for val, l in s.choices if l == lab), lab)
                    if isinstance(s.value, int) and not isinstance(v, int):
                        v = int(v)
                elif s.kind == "int":
                    txt = var.get().strip()
                    if txt == "" and s.value is None:
                        continue
                    try:
                        v = int(txt, 0)
                    except ValueError:
                        raise TweakError(f"{s.label}: '{txt}' is not a whole number.")
                    if (s.lo is not None and v < s.lo) or (s.hi is not None and v > s.hi):
                        raise TweakError(f"{s.label}: must be between {s.lo} and {s.hi}.")
                else:
                    v = var.get().strip()
                if v != s.value:
                    out.append((s, v))
            return out

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.backend = backend
            self.nodes: Dict[str, Node] = {}
            self.journal = []
            self.q = queue.Queue()
            self.current = None
            self.scanning = False
            self.known = set()
            self.prev_devs = None
            self.admin = backend.is_admin()
            self.interval = 15000 if os.name == "nt" else 3000
            self.title(f"{APP} - {backend.name}" + ("  [DEMO]" if backend.simulate else ""))
            self.geometry("1320x820")
            self.minsize(980, 600)
            self.configure(bg=C["bg"])
            self._style()
            self._menu()
            self._layout()
            self.after(80, self._poll)
            self.after(self.interval, self._auto_tick)
            self.refresh(initial=True)

        # ---- look & layout -------------------------------------------------
        def _style(self):
            st = ttk.Style(self)
            if "clam" in st.theme_names():
                st.theme_use("clam")
            base = tkfont.nametofont("TkDefaultFont")
            base.configure(size=10)
            fam = base.actual("family")
            self.f_bold = (fam, 10, "bold")
            self.f_title = (fam, 15, "bold")
            st.configure(".", background=C["bg"], font=(fam, 10))
            st.configure("Panel.TFrame", background=C["panel"])
            st.configure("Panel.TCheckbutton", background=C["panel"])
            st.configure("TLabel", background=C["bg"])
            st.configure("Bold.TLabel", background=C["panel"], font=self.f_bold)
            st.configure("Title.TLabel", background=C["panel"], font=self.f_title)
            st.configure("Muted.TLabel", background=C["panel"], foreground=C["muted"])
            st.configure("Help.TLabel", background=C["panel"], foreground=C["muted"],
                         font=(fam, 9))
            st.configure("Status.TLabel", background=C["bg"], foreground=C["muted"])
            st.configure("Treeview", rowheight=24, background=C["panel"],
                         fieldbackground=C["panel"], bordercolor=C["line"])
            st.configure("Treeview.Heading", font=self.f_bold, background="#eceff3")
            st.map("Treeview", background=[("selected", "#dbe7fb")],
                   foreground=[("selected", "#111")])
            st.configure("Accent.TButton", foreground="#fff", background=C["accent"],
                         bordercolor=C["accent"], padding=(12, 5))
            st.map("Accent.TButton", background=[("active", "#2559b3"), ("disabled", "#9db7e6")])
            st.configure("Danger.TButton", foreground=C["danger"], padding=(10, 4))
            st.configure("TButton", padding=(10, 4))
            st.configure("TNotebook", background=C["bg"], borderwidth=0)
            st.configure("TNotebook.Tab", padding=(14, 6))
            st.configure("Banner.TFrame", background="#fff4e0")
            st.configure("Banner.TLabel", background="#fff4e0", foreground="#7a4a00")
            st.configure("Demo.TFrame", background="#e8f0fe")
            st.configure("Demo.TLabel", background="#e8f0fe", foreground="#1a4fa0")

        def _menu(self):
            m = tk.Menu(self)
            f = tk.Menu(m, tearoff=0)
            f.add_command(label="Refresh", accelerator="F5", command=lambda: self.refresh(force=True))
            f.add_separator()
            f.add_command(label="Save profile…", command=self.save_profile)
            f.add_command(label="Load & apply profile…", command=self.load_profile)
            f.add_command(label="Make changes permanent…", command=self.persistence)
            f.add_command(label="Export report…", command=self.export_report)
            f.add_separator()
            f.add_command(label="Quit", command=self.destroy)
            m.add_cascade(label="File", menu=f)
            v = tk.Menu(m, tearoff=0)
            self.v_ifaces = tk.BooleanVar(value=True)
            self.v_empty = tk.BooleanVar(value=True)
            self.v_unused = tk.BooleanVar(value=False)
            self.v_auto = tk.BooleanVar(value=os.name != "nt")
            v.add_checkbutton(label="Show interfaces", variable=self.v_ifaces,
                              command=self._rebuild_tree)
            v.add_checkbutton(label="Show empty ports", variable=self.v_empty,
                              command=self._rebuild_tree)
            v.add_checkbutton(label="Show 'not used' ports", variable=self.v_unused,
                              command=self._rebuild_tree)
            v.add_separator()
            v.add_checkbutton(label=f"Auto-refresh every {self.interval // 1000} s",
                              variable=self.v_auto)
            v.add_command(label="Expand all", command=lambda: self._expand(True))
            v.add_command(label="Collapse all", command=lambda: self._expand(False))
            m.add_cascade(label="View", menu=v)
            h = tk.Menu(m, tearoff=0)
            h.add_command(label="What can be changed?", command=self.show_help)
            if not self.backend.simulate and os.name != "nt":
                h.add_command(label="Open demo mode (simulated PC)", command=self.open_demo)
            h.add_command(label="About", command=lambda: messagebox.showinfo(
                "About", f"{APP} {VERSION}\nBackend: {self.backend.name}\nPython "
                f"{platform.python_version()} on {platform.system()} {platform.release()}"))
            m.add_cascade(label="Help", menu=h)
            self.config(menu=m)
            self.bind("<F5>", lambda e: self.refresh(force=True))

        def _layout(self):
            if self.backend.simulate:
                b = ttk.Frame(self, style="Demo.TFrame", padding=(12, 6))
                b.pack(fill="x")
                ttk.Label(b, style="Demo.TLabel", text="DEMO MODE - a simulated PC. Nothing on "
                          "your real machine is touched. Try anything!").pack(side="left")
            elif not self.admin:
                b = ttk.Frame(self, style="Banner.TFrame", padding=(12, 6))
                b.pack(fill="x")
                ttk.Label(b, style="Banner.TLabel", text="Read-only: changing USB settings "
                          "needs administrator/root rights.").pack(side="left")
                ttk.Button(b, text="Relaunch as administrator",
                           command=self.relaunch).pack(side="right")

            top = ttk.Frame(self, padding=(10, 8, 10, 0))
            top.pack(fill="x")
            ttk.Button(top, text="⟳ Refresh", command=lambda: self.refresh(force=True)).pack(side="left")
            ttk.Button(top, text="Save profile", command=self.save_profile).pack(side="left", padx=4)
            ttk.Button(top, text="Load profile", command=self.load_profile).pack(side="left")
            ttk.Button(top, text="Make permanent", command=self.persistence).pack(side="left", padx=4)
            self.search = tk.StringVar()
            self.search.trace_add("write", lambda *a: self._rebuild_tree())
            ttk.Entry(top, textvariable=self.search, width=28).pack(side="right")
            ttk.Label(top, text="Filter:").pack(side="right", padx=4)

            self.nb = ttk.Notebook(self)
            self.nb.pack(fill="both", expand=True, padx=10, pady=8)

            # -- Ports & devices tab
            t1 = ttk.Frame(self.nb)
            self.nb.add(t1, text="  Ports & Devices  ")
            pw = ttk.PanedWindow(t1, orient="horizontal")
            pw.pack(fill="both", expand=True)
            left = ttk.Frame(pw)
            cols = ("type", "status", "speed", "power")
            self.tree = ttk.Treeview(left, columns=cols, selectmode="browse")
            for c, w, t in (("#0", 380, "USB topology"), ("type", 90, "Type"),
                            ("status", 100, "Status"), ("speed", 115, "Speed"),
                            ("power", 75, "Power")):
                self.tree.heading(c, text=t, anchor="w")
                self.tree.column(c, width=w, minwidth=50, stretch=(c == "#0"), anchor="w")
            vs = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vs.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vs.pack(side="right", fill="y")
            self.tree.tag_configure("disabled", foreground=C["danger"])
            self.tree.tag_configure("blocked", foreground=C["danger"])
            self.tree.tag_configure("error", foreground=C["danger"])
            self.tree.tag_configure("empty", foreground="#9aa1ab")
            self.tree.tag_configure("suspended", foreground=C["warn"])
            self.tree.tag_configure("unbound", foreground=C["danger"])
            self.tree.bind("<<TreeviewSelect>>", self._on_select)
            pw.add(left, weight=3)

            right = ttk.Frame(pw, style="Panel.TFrame")
            pw.add(right, weight=2)
            hdr = ttk.Frame(right, style="Panel.TFrame", padding=(14, 12, 14, 4))
            hdr.pack(fill="x")
            self.h_title = ttk.Label(hdr, text="Select a port or device", style="Title.TLabel")
            self.h_title.pack(anchor="w")
            self.h_sub = ttk.Label(hdr, text="", style="Muted.TLabel")
            self.h_sub.pack(anchor="w")
            self.dnb = ttk.Notebook(right)
            self.dnb.pack(fill="both", expand=True, padx=6, pady=6)
            # overview
            ov = ttk.Frame(self.dnb, style="Panel.TFrame")
            self.info = ttk.Treeview(ov, columns=("k", "v"), show="headings")
            self.info.heading("k", text="Property", anchor="w")
            self.info.heading("v", text="Value", anchor="w")
            self.info.column("k", width=190, stretch=False)
            self.info.column("v", width=320)
            self.info.pack(fill="both", expand=True)
            self.info.bind("<Double-1>", self._copy_info)
            self.dnb.add(ov, text="Overview")
            # settings
            sf = ttk.Frame(self.dnb, style="Panel.TFrame")
            self.form = SettingsForm(sf)
            self.form.pack(fill="both", expand=True)
            bar = ttk.Frame(sf, style="Panel.TFrame", padding=10)
            bar.pack(fill="x")
            self.btn_apply = ttk.Button(bar, text="Apply changes", style="Accent.TButton",
                                        command=self.apply_settings)
            self.btn_apply.pack(side="right")
            ttk.Button(bar, text="Revert", command=lambda: self.show_detail(self.current, True)
                       ).pack(side="right", padx=6)
            self.dnb.add(sf, text="Settings")
            # actions
            af = ttk.Frame(self.dnb, style="Panel.TFrame")
            self.act_form = ttk.Frame(af, style="Panel.TFrame", padding=14)
            self.act_form.pack(fill="both", expand=True)
            self._act_helps = []
            self.act_form.bind("<Configure>", lambda e: [h.configure(
                wraplength=max(260, e.width - 40)) for h in self._act_helps])
            self.dnb.add(af, text="Actions")

            # -- Global tab
            t2 = ttk.Frame(self.nb, style="Panel.TFrame")
            self.nb.add(t2, text="  Global Settings  ")
            ttk.Label(t2, style="Muted.TLabel", padding=(14, 10, 14, 0), wraplength=1000,
                      text="System-wide USB behaviour. Applies to all ports and to devices "
                           "plugged in after the change.").pack(anchor="w")
            self.gform = SettingsForm(t2)
            self.gform.pack(fill="both", expand=True)
            gb = ttk.Frame(t2, style="Panel.TFrame", padding=10)
            gb.pack(fill="x")
            ttk.Button(gb, text="Apply global changes", style="Accent.TButton",
                       command=self.apply_global).pack(side="right")
            ttk.Button(gb, text="Reload", command=self.load_global).pack(side="right", padx=6)

            # -- Quick tweaks
            t3 = ttk.Frame(self.nb, style="Panel.TFrame", padding=16)
            self.nb.add(t3, text="  Quick Tweaks  ")
            ttk.Label(t3, text="One-click recipes", style="Title.TLabel").grid(
                row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
            for i, (k, lbl, desc) in enumerate(self.backend.presets(), start=1):
                b = ttk.Button(t3, text=lbl, width=36,
                               command=lambda k=k, l=lbl: self.run_preset(k, l))
                b.grid(row=i, column=0, sticky="w", pady=4)
                if not self.admin:
                    b.state(["disabled"])
                ttk.Label(t3, text=desc, style="Muted.TLabel", wraplength=680).grid(
                    row=i, column=1, sticky="w", padx=14)

            # -- Log
            t4 = ttk.Frame(self.nb)
            self.nb.add(t4, text="  Event Log  ")
            self.logbox = tk.Text(t4, height=10, wrap="word", bd=0, padx=10, pady=8,
                                  font=MONO, bg=C["panel"])
            ls = ttk.Scrollbar(t4, orient="vertical", command=self.logbox.yview)
            self.logbox.configure(yscrollcommand=ls.set, state="disabled")
            lb = ttk.Frame(t4)
            lb.pack(side="bottom", fill="x", pady=4)
            ttk.Button(lb, text="Clear", command=self._clear_log).pack(side="right")
            ttk.Button(lb, text="Save log…", command=self._save_log).pack(side="right", padx=6)
            self.logbox.pack(side="left", fill="both", expand=True)
            ls.pack(side="right", fill="y")
            for t, c in (("ok", C["ok"]), ("err", C["danger"]), ("ev", C["accent"]),
                         ("muted", C["muted"])):
                self.logbox.tag_configure(t, foreground=c)

            self.status = ttk.Label(self, text="", style="Status.TLabel", padding=(12, 0, 12, 6))
            self.status.pack(fill="x")
            self.load_global()

        # ---- background work ---------------------------------------------
        def bg(self, label, fn, done=None):
            self.status.configure(text=label + "…")
            self.configure(cursor="watch")

            def worker():
                try:
                    self.q.put(("ok", label, fn(), done))
                except Exception as e:  # noqa
                    self.q.put(("err", label, e, done))
            threading.Thread(target=worker, daemon=True).start()

        def _poll(self):
            try:
                while True:
                    st, label, res, done = self.q.get_nowait()
                    self.configure(cursor="")
                    if st == "err":
                        msg = str(res) if isinstance(res, TweakError) else f"{type(res).__name__}: {res}"
                        self.log(f"{label}: {msg}", "err")
                        self.status.configure(text=f"{label} failed")
                        if not label.startswith("Scanning"):
                            messagebox.showerror(APP, msg)
                    else:
                        self.status.configure(text="Ready")
                    if done:
                        done(res if st == "ok" else None)
            except queue.Empty:
                pass
            self.after(80, self._poll)

        def _auto_tick(self):
            if self.v_auto.get() and not self.scanning:
                self.refresh(quiet=True)
            self.after(self.interval, self._auto_tick)

        # ---- scanning ---------------------------------------------------
        def refresh(self, force=False, quiet=False, initial=False):
            if self.scanning:
                return
            self.scanning = True

            def done(nodes):
                self.scanning = False
                if nodes is None:
                    return
                self.nodes = {n.id: n for n in nodes}
                self._events()
                self._rebuild_tree(initial=initial)
                if self.current in self.nodes:
                    self.show_detail(self.current, reload_form=force)
                elif self.current:
                    self.current = None
                    self._clear_detail()
                nd = sum(1 for n in nodes if n.kind in ("device", "hub"))
                npo = sum(1 for n in nodes if n.kind == "port")
                nc = sum(1 for n in nodes if n.kind == "controller")
                self.status.configure(text=f"{nc} controllers · {npo} ports · {nd} devices · "
                                           f"updated {time.strftime('%H:%M:%S')}")
                if initial and not nodes:
                    self.log("No USB information found on this system.", "err")
            if not quiet:
                self.status.configure(text="Scanning USB…")
            threading.Thread(target=lambda: self._scan_worker(done), daemon=True).start()

        def _scan_worker(self, done):
            try:
                res = self.backend.scan()
                self.q.put(("ok", "Scanning", res, done))
            except Exception as e:  # noqa
                self.q.put(("err", "Scanning USB", e, done))

        def _events(self):
            cur = {n.id: n.name for n in self.nodes.values() if n.kind in ("device", "hub")}
            if self.prev_devs is not None:
                for k in cur.keys() - self.prev_devs.keys():
                    self.log(f"Connected:    {cur[k]}  ({k})", "ev")
                for k in self.prev_devs.keys() - cur.keys():
                    self.log(f"Disconnected: {self.prev_devs[k]}  ({k})", "ev")
            else:
                self.log(f"Found {len(cur)} USB devices.", "muted")
            self.prev_devs = cur

        def _visible(self):
            show = {}
            for nid, n in self.nodes.items():
                if n.kind == "interface" and not self.v_ifaces.get():
                    continue
                if n.kind == "port":
                    ct = n.info.get("Connect type", "")
                    if ct == "not used" and not self.v_unused.get() and n.status == "empty":
                        continue
                    if n.status == "empty" and not self.v_empty.get():
                        continue
                show[nid] = n
            q = self.search.get().strip().lower() if hasattr(self, "search") else ""
            if not q:
                return set(show)
            match = {nid for nid, n in show.items()
                     if q in (n.name + " " + n.id + " " + " ".join(n.info.values())).lower()}
            vis = set(match)
            for nid in match:
                p = self.nodes[nid].parent
                while p and p in self.nodes:
                    vis.add(p)
                    p = self.nodes[p].parent
            changed = True
            while changed:
                changed = False
                for nid, n in show.items():
                    if nid not in vis and n.parent in match:
                        vis.add(nid)
                        match.add(nid)
                        changed = True
            return vis & set(show)

        def _rebuild_tree(self, initial=False):
            if not hasattr(self, "tree"):
                return
            opened = set()

            def walk(item):
                for c in self.tree.get_children(item):
                    if self.tree.item(c, "open"):
                        opened.add(c)
                    walk(c)
            walk("")
            y = self.tree.yview()[0]
            self.tree.delete(*self.tree.get_children())
            vis = self._visible()
            kids = {}
            for n in sorted(self.nodes.values(), key=lambda x: x.order):
                kids.setdefault(n.parent if n.parent in self.nodes else None, []).append(n)
            searching = bool(self.search.get().strip())

            def add(n, parent):
                if n.id not in vis:
                    return
                default_open = n.kind in ("controller", "roothub", "hub") or \
                    (n.kind == "port" and n.status == "connected")
                is_open = n.id in opened or (n.id not in self.known and default_open) or searching
                tag = n.style or ("disabled" if n.status == "disabled" else "")
                self.tree.insert(parent, "end", iid=n.id, text=f" {ICON.get(n.kind, '')}  {n.name}",
                                 values=(KIND.get(n.kind, n.kind), n.status, n.speed, n.power),
                                 open=is_open, tags=(tag,) if tag else ())
                for c in kids.get(n.id, []):
                    add(c, n.id)
            for n in kids.get(None, []):
                add(n, "")
            self.known |= set(self.nodes)
            if self.current and self.tree.exists(self.current):
                self.tree.selection_set(self.current)
                if initial:
                    self.tree.see(self.current)
            self.tree.yview_moveto(y)

        def _expand(self, state):
            def walk(i):
                for c in self.tree.get_children(i):
                    self.tree.item(c, open=state)
                    walk(c)
            walk("")

        # ---- detail --------------------------------------------------------
        def _on_select(self, _):
            sel = self.tree.selection()
            if not sel or sel[0] == self.current:
                return
            self.current = sel[0]
            self.show_detail(self.current, True)

        def _clear_detail(self):
            self.h_title.configure(text="Select a port or device")
            self.h_sub.configure(text="")
            self.info.delete(*self.info.get_children())
            self.form.load([], False, "")
            for w in self.act_form.winfo_children():
                w.destroy()

        def show_detail(self, nid, reload_form=False):
            n = self.nodes.get(nid)
            if not n:
                return self._clear_detail()
            self.h_title.configure(text=n.name)
            tags = ", ".join(sorted(n.tags - {"hub"}))
            self.h_sub.configure(text=f"{KIND.get(n.kind)} · {n.id}" +
                                 (f" · {n.status}" if n.status else "") +
                                 (f" · contains: {tags}" if tags else ""))
            self.info.delete(*self.info.get_children())
            for k, v in n.info.items():
                if v not in ("", None, "- / -", "-/-"):
                    self.info.insert("", "end", values=(k, v))
            if reload_form:
                self.form.load(n.settings, self.admin)
                self.btn_apply.state(["!disabled"] if self.admin and any(
                    s.writable for s in n.settings) else ["disabled"])
                for w in self.act_form.winfo_children():
                    w.destroy()
                self._act_helps = []
                if not n.actions:
                    ttk.Label(self.act_form, text="No actions for this item.",
                              style="Muted.TLabel").pack(anchor="w")
                for i, a in enumerate(n.actions):
                    b = ttk.Button(self.act_form, text=a.label, width=34,
                                   style="Danger.TButton" if a.disruptive else "TButton",
                                   command=lambda a=a: self.do_action(a))
                    b.grid(row=2 * i, column=0, sticky="w", pady=(8, 0))
                    if not self.admin and a.key != "rescan":
                        b.state(["disabled"])
                    h = ttk.Label(self.act_form, text=a.desc, style="Help.TLabel",
                                  wraplength=max(260, self.act_form.winfo_width() - 40),
                                  justify="left")
                    h.grid(row=2 * i + 1, column=0, sticky="w", padx=2)
                    self._act_helps.append(h)

        def _copy_info(self, _):
            it = self.info.focus()
            if it:
                v = self.info.item(it, "values")[1]
                self.clipboard_clear()
                self.clipboard_append(v)
                self.status.configure(text=f"Copied: {v}")

        def _subtree_tags(self, nid):
            tags = set()
            stack = [nid]
            while stack:
                x = stack.pop()
                n = self.nodes.get(x)
                if n:
                    tags |= n.tags
                stack += [c.id for c in self.nodes.values() if c.parent == x]
            return tags

        def _input_warning(self, nid):
            t = self._subtree_tags(nid)
            if t & {"keyboard", "mouse", "hid"}:
                return ("\n\n⚠ A keyboard/mouse/input device is connected here. If it is your "
                        "only one, you may lose control until the change is undone or the PC "
                        "is restarted.")
            if "storage" in t:
                return "\n\n⚠ A storage drive is connected here - unsaved data may be lost."
            return ""

        # ---- apply -----------------------------------------------------
        def apply_settings(self):
            n = self.nodes.get(self.current)
            if not n:
                return
            try:
                ch = self.form.changes()
            except TweakError as e:
                return messagebox.showerror(APP, str(e))
            if not ch:
                self.status.configure(text="Nothing changed.")
                return
            warns = [s.warn[v] for s, v in ch if v in s.warn]
            if warns:
                if not messagebox.askyesno("Confirm", "\n".join(warns) +
                                           self._input_warning(n.id) + "\n\nContinue?",
                                           icon="warning"):
                    return

            def work():
                out = []
                for s, v in ch:
                    try:
                        res = self.backend.apply(n, s.key, v)
                        self._journal("node", n, s.key, v, res)
                        out.append((True, f"{n.name}: {s.label} → {v}"))
                    except TweakError as e:
                        out.append((False, f"{n.name}: {s.label}: {e}"))
                return out

            def done(out):
                for ok, msg in out or []:
                    self.log(("✓ " if ok else "✗ ") + msg, "ok" if ok else "err")
                bad = [m for ok, m in (out or []) if not ok]
                if bad:
                    messagebox.showerror(APP, "\n\n".join(bad))
                self.refresh(force=True)
            self.bg("Applying", work, done)

        def do_action(self, a):
            n = self.nodes.get(self.current)
            if not n:
                return
            if a.danger or a.disruptive:
                msg = (a.danger or a.desc) + (self._input_warning(n.id) if a.disruptive else "")
                if not messagebox.askyesno(a.label, msg + "\n\nContinue?", icon="warning"):
                    return

            def done(res):
                if res:
                    self.log("✓ " + res, "ok")
                    self._journal("action", n, a.key, None, None)
                self.after(600, lambda: self.refresh(force=True))
            self.bg(a.label, lambda: self.backend.action(n, a.key), done)

        def load_global(self):
            def done(lst):
                self.gform.load(lst or [], self.admin, "No global settings available.")
            self.bg("Reading global settings", self.backend.global_settings, done)

        def apply_global(self):
            try:
                ch = self.gform.changes()
            except TweakError as e:
                return messagebox.showerror(APP, str(e))
            if not ch:
                self.status.configure(text="Nothing changed.")
                return

            def work():
                out = []
                for s, v in ch:
                    try:
                        res = self.backend.apply_global(s.key, v)
                        self.journal.append({"scope": "global", "key": s.key, "value": v,
                                             "result": res, "time": time.time()})
                        out.append((True, f"{s.label} → {v}"))
                    except TweakError as e:
                        out.append((False, f"{s.label}: {e}"))
                return out

            def done(out):
                for ok, msg in out or []:
                    self.log(("✓ " if ok else "✗ ") + msg, "ok" if ok else "err")
                self.load_global()
            self.bg("Applying global settings", work, done)

        def run_preset(self, key, label):
            if not messagebox.askyesno(label, f"Apply '{label}' to all USB devices and ports?"):
                return
            nodes = list(self.nodes.values())

            def work():
                before = {(n.id, s.key): s.value for n in nodes for s in n.settings}
                msgs = self.backend.run_preset(key, nodes)
                after = {n.id: n for n in self.backend.scan()}
                for (nid, k), v in before.items():
                    n2 = after.get(nid)
                    if not n2:
                        continue
                    s2 = next((s for s in n2.settings if s.key == k), None)
                    if s2 and s2.value != v:
                        self._journal("node", n2, k, s2.value,
                                      self._result_for(n2, s2))
                if key in ("perf", "saver"):
                    for g in self.backend.global_settings():
                        if g.key in ("usbcore.autosuspend", "pc:ss:0", "pc:ss:1",
                                     "pc:lpm:0", "pc:lpm:1"):
                            self.journal = [j for j in self.journal if j.get("key") != g.key]
                            self.journal.append({"scope": "global", "key": g.key,
                                                 "value": g.value, "result": self._gresult(g),
                                                 "time": time.time()})
                return msgs

            def done(msgs):
                self.log(f"Quick tweak: {label}", "ev")
                for m in msgs or []:
                    self.log("   " + m, "err" if m.startswith("✗") else "ok")
                self.refresh(force=True)
                self.load_global()
                self.nb.select(3)
            self.bg(label, work, done)

        def _result_for(self, n, s):
            if isinstance(self.backend, LinuxBackend) and "base" in s.meta:
                p = os.path.join(s.meta["base"], s.meta["attr"])
                return {"path": self.backend._pretty(p), "raw": self.backend._encode(s, s.value),
                        "attr": s.meta["attr"], "kind": n.kind, "vid": n.meta.get("vid"),
                        "pid": n.meta.get("pid"), "kname": os.path.basename(n.path)}
            if s.key == "acpi_wake":
                return {"acpi": s.meta["acpi"], "raw": "enabled" if s.value else "disabled",
                        "kind": "acpi"}
            return {"kind": n.kind, "key": s.key, "raw": s.value}

        def _gresult(self, s):
            if isinstance(self.backend, LinuxBackend):
                p = os.path.join(s.meta["base"], s.meta["attr"])
                return {"path": self.backend._pretty(p), "raw": self.backend._encode(s, s.value),
                        "param": s.key, "kind": "global"}
            return {"kind": "global", "key": s.key, "raw": s.value}

        def _journal(self, scope, n, key, value, result):
            if scope == "action":
                return
            self.journal = [j for j in self.journal
                            if not (j.get("id") == n.id and j.get("key") == key)]
            self.journal.append({"scope": scope, "id": n.id, "match": self.backend.match_key(n),
                                 "name": n.name, "key": key, "value": value, "result": result,
                                 "time": time.time()})

        # ---- profiles / persistence ---------------------------------------
        def save_profile(self):
            if not self.journal:
                return messagebox.showinfo(APP, "No changes have been made in this session "
                                                "yet, so there is nothing to save.")
            fn = filedialog.asksaveasfilename(defaultextension=".json",
                                              filetypes=[("USB profile", "*.json")],
                                              initialfile="usb-profile.json")
            if not fn:
                return
            data = {"app": APP, "version": VERSION, "backend": self.backend.name,
                    "created": datetime.datetime.now().isoformat(timespec="seconds"),
                    "changes": [{k: v for k, v in j.items() if k != "result"}
                                for j in self.journal]}
            with open(fn, "w") as f:
                json.dump(data, f, indent=2)
            self.log(f"Saved profile with {len(self.journal)} changes to {fn}", "ok")

        def load_profile(self):
            fn = filedialog.askopenfilename(filetypes=[("USB profile", "*.json"), ("All", "*")])
            if not fn:
                return
            try:
                with open(fn) as f:
                    data = json.load(f)
                changes = data["changes"]
            except (OSError, ValueError, KeyError) as e:
                return messagebox.showerror(APP, f"Could not read profile: {e}")
            if not messagebox.askyesno(APP, f"Apply {len(changes)} settings from this profile?"):
                return
            nodes = dict(self.nodes)

            def work():
                out = []
                for c in changes:
                    try:
                        if c["scope"] == "global":
                            res = self.backend.apply_global(c["key"], c["value"])
                            self.journal.append({**c, "result": res})
                            out.append((True, f"global {c['key']} → {c['value']}"))
                            continue
                        n = nodes.get(c["id"])
                        if n is None or self.backend.match_key(n) != c.get("match"):
                            want = (c.get("match") or "").split("@")[0]
                            n = next((x for x in nodes.values() if want and want != ":" and
                                      self.backend.match_key(x).split("@")[0] == want), n)
                        if n is None:
                            out.append((False, f"{c.get('name', c['id'])}: not connected - skipped"))
                            continue
                        res = self.backend.apply(n, c["key"], c["value"])
                        self._journal("node", n, c["key"], c["value"], res)
                        out.append((True, f"{n.name}: {c['key']} → {c['value']}"))
                    except TweakError as e:
                        out.append((False, f"{c.get('name', c.get('key'))}: {e}"))
                return out

            def done(out):
                self.log(f"Profile {os.path.basename(fn)}:", "ev")
                for ok, m in out or []:
                    self.log(("   ✓ " if ok else "   ✗ ") + m, "ok" if ok else "err")
                self.refresh(force=True)
                self.load_global()
            self.bg("Applying profile", work, done)

        def persistence(self):
            files = self.backend.persistence(self.journal)
            w = tk.Toplevel(self)
            w.title("Make changes permanent")
            w.geometry("900x560")
            ttk.Label(w, padding=10, wraplength=860, text=(
                "Live USB changes are reset at reboot. These files re-apply the changes you "
                "made in this session. Install instructions are at the top of each file."
                if self.journal else "You haven't changed anything yet this session - "
                "the files below are empty templates.")).pack(anchor="w")
            nb = ttk.Notebook(w)
            nb.pack(fill="both", expand=True, padx=10)
            for name, txt in files.items():
                t = tk.Text(nb, wrap="none", font=MONO, padx=8, pady=8)
                t.insert("1.0", txt)
                nb.add(t, text=name)

            def save_all():
                d = filedialog.askdirectory(parent=w)
                if not d:
                    return
                for name, txt in files.items():
                    fn = os.path.join(d, name.split(" ")[0])
                    with open(fn, "w") as f:
                        f.write(txt)
                    if fn.endswith(".sh"):
                        os.chmod(fn, 0o755)
                self.log(f"Saved {len(files)} persistence files to {d}", "ok")
                messagebox.showinfo(APP, f"Saved to {d}", parent=w)
            ttk.Button(w, text="Save all to folder…", style="Accent.TButton",
                       command=save_all).pack(side="right", padx=10, pady=10)

        def export_report(self):
            fn = filedialog.asksaveasfilename(defaultextension=".txt",
                                              initialfile="usb-report.txt")
            if not fn:
                return
            kids = {}
            for n in sorted(self.nodes.values(), key=lambda x: x.order):
                kids.setdefault(n.parent if n.parent in self.nodes else None, []).append(n)
            lines = [f"{APP} report - {datetime.datetime.now():%Y-%m-%d %H:%M}",
                     f"Backend: {self.backend.name}", ""]

            def walk(n, d):
                lines.append("  " * d + f"{KIND[n.kind]}: {n.name}  [{n.status}] {n.speed} {n.power}")
                for k, v in n.info.items():
                    if v:
                        lines.append("  " * d + f"    {k}: {v}")
                for s in n.settings:
                    lines.append("  " * d + f"    * {s.label} = {s.value}")
                for c in kids.get(n.id, []):
                    walk(c, d + 1)
            for n in kids.get(None, []):
                walk(n, 0)
            with open(fn, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
            self.log(f"Report written to {fn}", "ok")

        # ---- misc ----------------------------------------------------------
        def log(self, msg, tag=""):
            self.logbox.configure(state="normal")
            self.logbox.insert("end", time.strftime("%H:%M:%S  "), "muted")
            self.logbox.insert("end", msg + "\n", tag)
            self.logbox.see("end")
            self.logbox.configure(state="disabled")

        def _clear_log(self):
            self.logbox.configure(state="normal")
            self.logbox.delete("1.0", "end")
            self.logbox.configure(state="disabled")

        def _save_log(self):
            fn = filedialog.asksaveasfilename(defaultextension=".log", initialfile="usb-events.log")
            if fn:
                with open(fn, "w", encoding="utf-8") as f:
                    f.write(self.logbox.get("1.0", "end"))

        def open_demo(self):
            cmd = [sys.executable] if getattr(sys, "frozen", False) else \
                [sys.executable, os.path.abspath(sys.argv[0])]
            try:
                subprocess.Popen(cmd + ["--demo"])
            except OSError as e:
                messagebox.showerror(APP, f"Could not start demo: {e}")

        def relaunch(self):
            if relaunch_elevated():
                self.destroy()
            else:
                messagebox.showerror(APP, "Could not relaunch automatically.\n\nLinux: run "
                                          "'sudo python3 usb_port_tweaker.py'\nWindows: "
                                          "right-click your terminal > Run as administrator.")

        def show_help(self):
            messagebox.showinfo("What can be changed?", (
                "Per port: on/off (power where the hardware supports it), power-cycle, USB3 "
                "link power states, idle power-off, enumeration quirks.\n\n"
                "Per device: enable/disable, reset, re-plug, suspend policy & delay, wake-up, "
                "LPM, persist, configuration, drivers.\n\n"
                "Per controller: restart, PCI reset, idle power, ACPI wake.\n\n"
                "Global: autosuspend, lockdown of new devices, storage blocking, buffers, "
                "timeouts, quirk lists.\n\n"
                "Not possible from any OS program: port voltage/current limits, XHCI hand-off, "
                "legacy USB, ErP/'USB power in S5', or re-mapping ports. Those are in your "
                "BIOS/UEFI setup (press Del/F2 at boot).\n\n" + self.backend.limitations()))

    App().mainloop()


def relaunch_elevated():
    frozen = getattr(sys, "frozen", False)
    script = os.path.abspath(sys.argv[0])
    args = sys.argv[1:]
    prefix = [] if frozen else [script]
    if os.name == "nt":
        params = " ".join(f'"{a}"' for a in prefix + args)
        try:
            return ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable,
                                                       params, None, 1) > 32
        except Exception:
            return False
    env = {k: os.environ[k] for k in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR",
                                      "XAUTHORITY") if k in os.environ}
    if "XAUTHORITY" not in env and os.path.exists(os.path.expanduser("~/.Xauthority")):
        env["XAUTHORITY"] = os.path.expanduser("~/.Xauthority")
    if shutil.which("pkexec"):
        subprocess.Popen(["pkexec", "env", *[f"{k}={v}" for k, v in env.items()],
                          sys.executable, *prefix, *args])
        return True
    return False


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def make_backend(demo):
    if demo and os.name == "nt":
        raise SystemExit("Demo mode is only available on Linux.")
    if demo:
        sysd, dev, proc = build_demo_root()
        return LinuxBackend(sysd, dev, proc, simulate=True)
    if sys.platform.startswith("linux"):
        return LinuxBackend()
    if os.name == "nt":
        return WindowsBackend()
    raise SystemExit(f"{APP}: {platform.system()} is not supported (Linux and Windows only). "
                     "Try --demo.")


def print_tree(backend):
    nodes = backend.scan()
    by = {n.id: n for n in nodes}
    kids = {}
    for n in nodes:
        kids.setdefault(n.parent if n.parent in by else None, []).append(n)

    def walk(n, d):
        print("   " * d + f"{n.kind:10} {n.name}  [{n.status}] {n.speed} {n.power}")
        for c in kids.get(n.id, []):
            walk(c, d + 1)
    for n in kids.get(None, []):
        walk(n, 0)


def main():
    ap = argparse.ArgumentParser(description=APP)
    ap.add_argument("--demo", action="store_true", help="run on a simulated PC")
    ap.add_argument("--list", action="store_true", help="print the USB tree and exit")
    a = ap.parse_args()
    backend = make_backend(a.demo)
    if a.list:
        print_tree(backend)
        return
    try:
        run_gui(backend)
    except ImportError:
        raise SystemExit("tkinter is missing. Linux: sudo apt install python3-tk "
                         "(or dnf install python3-tkinter). Windows: reinstall Python with "
                         "'tcl/tk' ticked.")


if __name__ == "__main__":
    main()
