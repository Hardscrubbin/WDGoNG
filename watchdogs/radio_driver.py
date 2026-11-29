"""Load the in-kernel driver of a plugged-in Wi-Fi card that has none bound
(multi-card [D]). WatchDogsGo supports the card itself; it does not "fix" the
player's system: no file under /etc is written, the module is loaded with an
explicit `modprobe <name>` (an alias `blacklist` line does not stop that) and
stays loaded until the next reboot. It is never unloaded by the game - a
global `modprobe -r` could cut other cards bound to the same driver.

Only modules from radio_detect's whitelist, chosen by the card's USB id, are
ever loaded; nothing typed by the player reaches modprobe.
"""
import fnmatch
import os
import re
import time

from watchdogs import radio_detect
from watchdogs.monitor_supervisor import Sys

USB_DIR = "/sys/bus/usb/devices"


def _all_aliases(s: Sys, module: str):
    """Every device pattern of the module (`modinfo -F alias`), on any bus;
    None = could not be read (never taken as 'nothing')."""
    rc, out, _e = s.run(["modinfo", "-F", "alias", module], timeout=10)
    if rc != 0:
        return None
    return [a.strip() for a in out.splitlines() if a.strip()]


def _aliases(s: Sys, module: str):
    """The USB device patterns the module binds; [] = none; None = unreadable."""
    al = _all_aliases(s, module)
    return None if al is None else [a for a in al if a.startswith("usb:")]


# device buses a module can bind hardware on (modalias prefixes). Other aliases
# (char-major-*, devname:*, net-pf-*, fs-*, crypto-*, ...) name no device.
_DEVICE_BUSES = {"pci", "sdio", "of", "platform", "acpi", "spi", "i2c", "mdio", "virtio",
                 "mhi", "pcmcia", "ssb", "bcma", "hid", "serio", "auxiliary", "dmi", "wmi"}


def _non_usb(s: Sys, module: str):
    """Device buses other than USB (sdio, pci, of, ...) the module binds, or None
    if unreadable. The game can only check USB devices, so such a module is
    never loaded by [D]."""
    al = _all_aliases(s, module)
    if al is None:
        return None
    return sorted({a.split(":", 1)[0] for a in al if a.split(":", 1)[0] in _DEVICE_BUSES})


def _ifaces(s: Sys, usbdir: str, port: str) -> list:
    return [i for i in s.listdir(os.path.join(usbdir, port)) if i.startswith(port + ":")]


def _matching(s: Sys, aliases: list, usbdir: str, unbound_only: bool = True) -> list:
    """USB devices (ports) the module would take: one of their INTERFACES (the
    kernel matches interfaces, not devices) has a modalias matching an alias and
    - by default - no driver yet. An interface WITHOUT a driver whose id cannot
    be read raises ValueError: the global load might take it, so it is never
    guessed to be someone else's."""
    out = []
    for base in s.listdir(usbdir):
        if ":" in base:
            continue
        for i in _ifaces(s, usbdir, base):
            bound = s.exists(os.path.join(usbdir, base, i, "driver"))
            if unbound_only and bound:
                continue
            ma = (s.read(os.path.join(usbdir, base, i, "modalias")) or "").strip()
            if not ma:
                if bound:
                    continue
                raise ValueError("cannot read the device id of USB %s - not loaded" % base)
            if not any(fnmatch.fnmatchcase(ma, a) for a in aliases):
                continue
            out.append(base)
            break
    return out


def _bound_to(s: Sys, usbdir: str, module: str) -> set:
    """Every USB interface ('port:cfg.if') now driven by `module`."""
    out = set()
    for base in s.listdir(usbdir):
        if ":" in base:
            continue
        for i in _ifaces(s, usbdir, base):
            mod = s.realpath(os.path.join(usbdir, base, i, "driver", "module"))
            if mod and os.path.basename(mod) == module:
                out.add(i)
    return out


def _phy_on_usb(s: Sys, port: str) -> str:
    """The wireless phy that now hangs off USB device `port`, or ''."""
    for phy in s.listdir("/sys/class/ieee80211"):
        real = os.path.realpath("/sys/class/ieee80211/%s/device" % phy)
        if re.search(r"/%s(:|/|$)" % re.escape(port), real):
            return phy
    return ""


def _bound_module(s: Sys, usbdir: str, port: str) -> str:
    """The kernel module now driving USB device `port` ('' = none)."""
    dev = os.path.join(usbdir, port)
    for i in s.listdir(dev):
        if i.startswith(port + ":"):
            mod = s.realpath(os.path.join(dev, i, "driver", "module"))
            if mod:
                return os.path.basename(mod)
    return ""


def load_for_usb(usb_port: str, s: Sys = None, usbdir: str = USB_DIR, settle_s: float = 8.0,
                 want_id: str = "", cancelled=None, run_dir: str = None):
    """(ok, message). Loads the whitelisted driver for the driverless card on
    `usb_port` after checking that this exact device (and, with `want_id`, the
    same USB id the player saw) is the only one it binds. One load at a time
    across game instances (flock)."""
    from watchdogs import monitor_supervisor as ms
    s = s or Sys()
    cancelled = cancelled or (lambda: False)
    if os.geteuid() != 0:
        return False, "loading a driver needs root"
    if not re.fullmatch(r"\d+-[\d.]+", usb_port or ""):
        return False, "not a USB card"
    run_dir = run_dir or ms.RUN_DIR
    try:
        ms.ensure_run_dir(run_dir)
        lfd = ms.take_lock(os.path.join(run_dir, "driver.lock"))
    except OSError as e:
        return False, "cannot lock: %s" % e
    if lfd is None:
        return False, "another driver load is running"
    try:
        return _load(s, usb_port, usbdir, settle_s, want_id, cancelled)
    finally:
        ms.drop_lock(lfd)


def _check(s: Sys, usb_port: str, usbdir: str, want_id: str):
    """(model, module) or raise ValueError(reason) - the card is the expected,
    only driverless device of that module."""
    dev = os.path.join(usbdir, usb_port)
    vid = (s.read(os.path.join(dev, "idVendor")) or "").strip().lower()
    pid = (s.read(os.path.join(dev, "idProduct")) or "").strip().lower()
    if want_id and "%s:%s" % (vid, pid) != want_id.lower():
        raise ValueError("a different card is plugged in there now - press [R]")
    hint = radio_detect._DRIVERLESS_HINT.get("%s:%s" % (vid, pid))
    if not hint:
        raise ValueError("unknown card %s:%s - no driver to load" % (vid, pid))
    model, module = hint
    aliases = _aliases(s, module)
    if not aliases:                          # None (unreadable) or [] (no USB devices)
        raise ValueError("%s is not available on this kernel (no device list)" % module)
    unbound = _matching(s, aliases, usbdir)
    if usb_port not in unbound:
        if usb_port not in _matching(s, aliases, usbdir, unbound_only=False):
            raise ValueError("%s on this kernel does not handle this %s variant" % (module, model))
        raise ValueError("%s already has a driver - press [R]" % model)
    if len(unbound) > 1:
        raise ValueError("%d cards without a driver would all take %s - leave only the one "
                         "you want plugged in" % (len(unbound), module))
    return model, module


def _load(s: Sys, usb_port: str, usbdir: str, settle_s: float, want_id: str, cancelled):
    try:
        model, module = _check(s, usb_port, usbdir, want_id)
    except ValueError as e:
        return False, str(e)
    if s.exists("/sys/module/%s" % module):
        return False, ("%s is loaded but did not take this card (unsupported variant or "
                       "firmware missing?)" % module)
    # what modprobe WOULD do: a plain insmod chain only - an `install` rule (often
    # `install x /bin/false`, a hard block) or a missing module is not overridden
    rc, out, err = s.run(["modprobe", "-n", "-v", module], timeout=10)
    plan = [ln for ln in out.splitlines() if ln.strip()]
    if rc != 0 or not plan:
        return False, "%s cannot be loaded on this kernel: %s" % (module, (err or out or "not found").strip()[:80])
    if any(not ln.startswith("insmod ") for ln in plan):
        return False, "%s is blocked by a system rule (%s) - not overridden" % (module, plan[0][:60])
    # every module the load brings in (dependencies, softdep rules) may take cards
    # too: refuse when any of them would bind a device other than the chosen one
    mods = []
    for ln in plan:
        m = re.search(r"/([^/\s]+?)\.ko(?:\.[a-z]+)?(?:\s|$)", ln)
        if m:
            mods.append(m.group(1).replace("-", "_"))
    for m in set(mods) | {module}:          # only USB can be checked: refuse anything else
        nu = _non_usb(s, m)
        if nu is None:
            return False, "cannot read which devices %s takes - not loaded" % m
        if nu:
            return False, ("loading %s would also load %s, which drives %s devices the game "
                           "cannot check - not loaded" % (module, m, "/".join(nu)))
    others = {}
    try:
        for m in mods:
            al = _aliases(s, m)
            if al is None:
                return False, "cannot read which devices %s takes - not loaded" % m
            for port in _matching(s, al, usbdir):
                if port != usb_port:
                    others.setdefault(port, m)
    except ValueError as e:
        return False, str(e)
    if others:
        return False, ("loading %s would also give a driver to the card on USB %s (%s) - "
                       "unplug it first" % (module, ", ".join(sorted(others)),
                                            ", ".join(sorted(set(others.values())))))
    try:                                    # the dry run took a while: check again now,
        # all aliases of the plan's modules FIRST (slow modinfo calls), then ONE
        # fresh pass over the USB devices right before the global load
        every = []
        for m in set(mods) | {module}:
            al = _aliases(s, m)
            if al is None:
                return False, "cannot read which devices %s takes - not loaded" % m
            every += al
        _check(s, usb_port, usbdir, want_id)
        busy = [p for p in _matching(s, every, usbdir) if p != usb_port]
        if busy:
            return False, ("loading %s would also give a driver to the card on USB %s - "
                           "unplug it first" % (module, ", ".join(sorted(busy))))
    except ValueError as e:
        return False, str(e)
    if cancelled():
        return False, "cancelled (quitting)"
    mods = sorted(set(mods) | {module})
    before = {m: _bound_to(s, usbdir, m) for m in mods}
    ok, msg = _modprobe_and_wait(s, usb_port, usbdir, settle_s, model, module)
    # whatever happened to OUR card: did the load take any other one too? (global)
    extra = sorted({i.split(":")[0] for m in mods for i in _bound_to(s, usbdir, m) - before[m]}
                   - {usb_port})
    if extra:
        msg += " - NOTE: the load ALSO gave a driver to the card on USB %s" % ", ".join(extra)
    return ok, msg


def _modprobe_and_wait(s: Sys, usb_port: str, usbdir: str, settle_s: float, model: str, module: str):
    rc, out, err = s.run(["modprobe", module], timeout=20)
    if rc != 0:
        return False, "modprobe %s failed: %s" % (module, (err or out).strip()[:80])
    end = time.monotonic() + settle_s
    phy = ""
    while time.monotonic() < end:
        phy = _phy_on_usb(s, usb_port)
        if phy:
            break
        time.sleep(0.25)
    if not phy:
        return False, "%s loaded, but the card did not come up (firmware?) - see dmesg" % module
    bound = _bound_module(s, usbdir, usb_port)
    if bound != module:
        return False, "the card is driven by %s, not %s - left as it is" % (bound or "nothing", module)
    return True, ("%s driver %s loaded for this boot (%s) - press [R]; it stays until reboot"
                  % (model, module, phy))
