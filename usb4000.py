"""
usb4000.py
==========

Driver wrapper for the Ocean Optics USB4000 miniature spectrometer.

Sits on top of python-seabreeze and presents the small, thread-safe interface
the monitor GUI needs: open / close, a wavelength axis, integration time, and
a single ``read()`` that returns one spectrum of raw detector counts.

A simulated device with the same interface (:class:`SimulatedUSB4000`) is
included so the GUI can be exercised with no hardware attached.

Requires:  numpy, seabreeze  (``pip install seabreeze``)

On Windows the USB4000 needs a usable USB driver before seabreeze can see it:

  * ``cseabreeze`` backend - install the Ocean Optics / OceanView drivers, or
  * ``pyseabreeze`` backend - install libusb and bind the device to WinUSB
    with Zadig (``pip install seabreeze[pyseabreeze]``).

If ``list_spectrometers()`` returns an empty list, that is almost always the
driver binding rather than the code.

Author: Michael Ellwood
"""

from __future__ import annotations

import os
import sys
import threading
import time

import numpy as np

# ---------------------------------------------------------------------------
# Constants for the USB4000
# ---------------------------------------------------------------------------

SATURATION_COUNTS = 65535.0          # 16-bit ADC
SATURATION_WARN_FRACTION = 0.92      # warn above ~60300 counts
DEFAULT_INTEGRATION_US = 100_000     # 100 ms
FALLBACK_INTEGRATION_LIMITS_US = (10, 65_535_000)


class SpectrometerError(RuntimeError):
    """Raised for any problem talking to the spectrometer."""


def _read_error(exc):
    """
    Explain a failed read, and say what to do about a timeout.

    seabreeze waits (integration time + 1 s) for a spectrum, so a long
    integration time is the usual reason a read times out rather than
    anything being wrong with the device.
    """
    text = str(exc)
    if "time" in text.lower() and "out" in text.lower():
        return (
            f"read timed out ({text}). The spectrometer did not return a "
            "spectrum in time - this is normally an integration time long "
            "enough that the USB transfer gives up. Reduce the integration "
            "time and try again."
        )
    return f"read failed: {text}"


# ---------------------------------------------------------------------------
# Signal processing helpers (shared by the driver and the GUI)
# ---------------------------------------------------------------------------

def boxcar(y, half_width):
    """Moving average over ``2 * half_width + 1`` pixels, edge padded."""
    hw = int(half_width)
    if hw <= 0:
        return y
    n = 2 * hw + 1
    kernel = np.ones(n, dtype=float) / n
    padded = np.pad(np.asarray(y, dtype=float), hw, mode="edge")
    return np.convolve(padded, kernel, mode="valid")


def spectrum_in_mode(raw, dark=None, reference=None, mode="raw"):
    """
    Convert raw counts into the requested display / logging quantity.

    Returns ``(values, label, problem)`` where *problem* is ``None`` or a short
    string explaining why the requested mode could not be produced (in which
    case *values* falls back to something displayable).

    mode is one of 'raw', 'dark', 'transmittance', 'absorbance'.
    """
    raw = np.asarray(raw, dtype=float)

    if mode == "raw":
        return raw, "counts", None

    if mode == "dark":
        if dark is None:
            return raw, "counts", "no dark spectrum stored"
        return raw - dark, "counts (dark corrected)", None

    if mode in ("transmittance", "absorbance"):
        if reference is None:
            return raw, "counts", "no reference spectrum stored"
        d = 0.0 if dark is None else np.asarray(dark, dtype=float)
        num = raw - d
        den = np.asarray(reference, dtype=float) - d
        with np.errstate(divide="ignore", invalid="ignore"):
            t = np.where(np.abs(den) > 1e-12, num / den, np.nan)
            if mode == "transmittance":
                return 100.0 * t, "transmittance (%)", None
            a = np.where(t > 0, -np.log10(np.where(t > 0, t, np.nan)), np.nan)
        return a, "absorbance", None

    raise ValueError(f"unknown mode: {mode!r}")


# ---------------------------------------------------------------------------
# seabreeze backend handling
# ---------------------------------------------------------------------------

def _add_conda_dll_path():
    """
    Make a conda environment's Library\\bin findable on Windows.

    libusb-1.0.dll installed by 'conda install libusb' lives there, and it is
    only on PATH while the environment is activated. Running the env's
    python.exe by full path from an ordinary prompt therefore fails to find
    it, so add the directory ourselves.
    """
    if sys.platform != "win32":
        return []
    added = []
    candidates = [
        os.path.join(sys.prefix, "Library", "bin"),
        os.path.join(sys.prefix, "Library", "mingw-w64", "bin"),
    ]
    if getattr(sys, "frozen", False):
        # In a PyInstaller build there is no Library\bin: libusb-1.0.dll sits
        # at the root of the bundle, or beside the exe. ctypes.util.find_library
        # searches PATH, which the bootloader does not always set for us.
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(meipass)
        candidates.append(os.path.dirname(os.path.abspath(sys.executable)))
    for path in candidates:
        if not os.path.isdir(path):
            continue
        try:
            os.add_dll_directory(path)
        except (OSError, AttributeError):
            pass
        if path not in os.environ.get("PATH", ""):
            os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")
        added.append(path)
    return added


_DLL_PATHS_ADDED = _add_conda_dll_path()

_backend_requested = None


class BackendLockedError(SpectrometerError):
    """
    Raised when the backend is changed after seabreeze has already loaded one.

    seabreeze picks its backend when ``seabreeze.spectrometers`` is first
    imported and caches it for the life of the process, so switching backends
    means restarting the program.
    """


def active_backend():
    """The backend seabreeze actually loaded, or None if it has not loaded yet."""
    if "seabreeze.spectrometers" not in sys.modules:
        return None
    try:
        from seabreeze.backends import get_backend

        name = getattr(get_backend(), "__name__", "") or ""
        return name.rsplit(".", 1)[-1] or _backend_requested
    except Exception:
        return _backend_requested


def probe_backends(names=("cseabreeze", "pyseabreeze")):
    """
    Ask each backend how many spectrometers it can see, without locking one in.

    Each backend's own API can enumerate devices without importing
    ``seabreeze.spectrometers``, which is what fixes the choice for the rest of
    the process. Returns ``{name: (count_or_None, error_or_None)}``, and stops
    early once a backend reports a device so the others never touch it.
    """
    results = {}
    for name in names:
        try:
            module = __import__(f"seabreeze.{name}", fromlist=["SeaBreezeAPI"])
            api = module.SeaBreezeAPI()
        except Exception as exc:
            results[name] = (None, str(exc))
            continue
        try:
            results[name] = (len(api.list_devices()), None)
        except Exception as exc:
            results[name] = (None, str(exc))
        if results[name][0]:
            break          # found one - leave the other backend alone
    return results


def choose_backend():
    """
    Pick the backend that can actually see a spectrometer.

    cseabreeze is tried first because it needs no extra libraries; pyseabreeze
    is used when cseabreeze comes up empty, which is the normal outcome when
    the device is bound to WinUSB by an inf that publishes a device interface
    GUID other than the Ocean Optics one (an NI-VISA inf, for instance).
    Falls back to whichever backend imports if neither sees anything.
    """
    results = probe_backends()
    for name, (count, _) in results.items():
        if count:
            return name, results
    for name, (count, error) in results.items():
        if error is None:
            return name, results
    return "cseabreeze", results


def use_backend(name):
    """
    Ask seabreeze to use a specific backend, before any device is opened.

    *name* is 'auto', 'cseabreeze' or 'pyseabreeze'. Returns the backend that
    will actually be used. Raises :class:`BackendLockedError` if seabreeze has
    already loaded a different one - the program has to be restarted for the
    change to take effect.
    """
    global _backend_requested
    if not name or name == "auto":
        current = active_backend()
        if current is not None:
            return current
        name, _ = choose_backend()

    current = active_backend()
    if current is not None:
        if current != name:
            raise BackendLockedError(
                f"seabreeze has already loaded the '{current}' backend in this "
                f"session and cannot switch to '{name}' - restart the program "
                f"(python USB4000_monitor_gui.py --backend {name})."
            )
        return current

    import seabreeze

    try:
        seabreeze.use(name)
    except Exception as exc:
        raise SpectrometerError(f"could not select the '{name}' backend: {exc}") from exc
    _backend_requested = name
    return name


def list_spectrometers():
    """
    All spectrometers seabreeze can see.

    Returns a list of seabreeze device objects (empty if none found).
    Raises :class:`SpectrometerError` if seabreeze itself is unusable.
    """
    if active_backend() is None:
        # Nothing has been chosen yet - pick the backend that can see a device
        # rather than letting seabreeze default to cseabreeze and find nothing.
        try:
            use_backend("auto")
        except SpectrometerError:
            pass
    try:
        import seabreeze.spectrometers as sb
    except Exception as exc:                                  # pragma: no cover
        raise SpectrometerError(
            f"seabreeze is not importable ({exc}). Install it with "
            "'pip install seabreeze' (add [pyseabreeze] for the pure-python backend)."
        ) from exc
    try:
        return list(sb.list_devices())
    except Exception as exc:
        raise SpectrometerError(f"seabreeze could not list devices: {exc}") from exc


def diagnostics():
    """
    A report on what is installed and what seabreeze can see.

    Written for working out why a spectrometer is not found on Windows, where
    the usual cause is the device being bound to the wrong USB driver.
    """
    lines = []

    def add(label, value):
        lines.append(f"{label:<26} {value}")

    add("python", sys.version.split()[0])
    add("platform", sys.platform)
    add("interpreter", sys.executable)

    for name in ("numpy", "PySide6", "pyqtgraph"):
        try:
            module = __import__(name)
            add(f"  {name}", getattr(module, "__version__", "installed"))
        except Exception:
            add(f"  {name}", "not installed")

    try:
        import seabreeze

        add("seabreeze version", getattr(seabreeze, "__version__", "unknown"))
    except Exception as exc:
        add("seabreeze", f"NOT INSTALLED ({exc})")
        lines.append("")
        lines.append(
            "Packages are per-interpreter, so install it into the SAME python\n"
            "shown above - not whichever one is first on the PATH:\n"
            f'    "{sys.executable}" -m pip install seabreeze'
        )
        return "\n".join(lines)

    for backend in ("cseabreeze", "pyseabreeze"):
        try:
            __import__(f"seabreeze.{backend}")
            add(f"  {backend}", "available")
        except Exception as exc:
            add(f"  {backend}", f"not available ({exc})")

    try:
        import usb.core  # noqa: F401

        add("pyusb", "installed")
    except Exception as exc:
        add("pyusb", f"not installed ({exc}) - needed by pyseabreeze")

    try:
        import usb.backend.libusb1 as libusb1

        add("libusb-1.0", "found" if libusb1.get_backend() else "NOT FOUND")
    except Exception:
        add("libusb-1.0", "could not be checked")

    add("backend requested", _backend_requested or "auto")

    if active_backend() is None and _backend_requested is None:
        # Only probe when the backend is still open - an explicit request is
        # respected, and the other backend never touches the device.
        for name, (count, error) in probe_backends().items():
            add(f"  {name} sees", count if error is None else f"error: {error}")

    try:
        devices = list_spectrometers()
        add("backend loaded", active_backend() or "none")
        add("spectrometers found", len(devices))
        for device in devices:
            lines.append(
                f"    {getattr(device, 'model', '?')}  "
                f"({getattr(device, 'serial_number', '?')})"
            )
    except SpectrometerError as exc:
        add("backend loaded", active_backend() or "none")
        add("spectrometers found", f"error: {exc}")

    if sys.platform == "win32":
        lines.append("")
        lines.append(
            "If nothing is found, check which driver owns the device:\n"
            "    Get-PnpDevice | Where-Object InstanceId -like '*VID_2457*' |\n"
            "        Format-List FriendlyName, Status, Class, Service, InstanceId\n"
            "\n"
            "  no rows            the spectrometer is not enumerating - cable/power\n"
            "  Service NIVIUSBK   NI-VISA (LabVIEW) owns it; seabreeze cannot see it\n"
            "  Service WinUsb     bound correctly, see below\n"
            "\n"
            "On WinUSB and still not found, the two backends differ in how they\n"
            "look for the device, and that decides what to do:\n"
            "\n"
            "  cseabreeze  finds devices by the Ocean Optics device interface GUID\n"
            "              {DBBAD306-1786-4f2e-A8AB-340D45F0653F}, which only\n"
            "              seabreeze's own OOI_USB4000.inf registers. A device\n"
            "              bound by the NI-VISA WinUSB inf publishes NI's GUID\n"
            "              instead (Class shows 'visaUsbDevice') and stays invisible.\n"
            "              Fix: Device Manager -> Update driver -> Let me pick ->\n"
            "              Have Disk -> OOI_USB4000.inf. This stops LabVIEW and\n"
            "              OceanView from seeing the spectrometer.\n"
            "\n"
            "  pyseabreeze goes through libusb, which claims any device whose\n"
            "              driver service is WinUSB, whatever the GUID. So it\n"
            "              works with the NI-VISA WinUSB binding left in place.\n"
            "              Fix: install libusb (conda install -c conda-forge\n"
            "              libusb) and run with --backend pyseabreeze."
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Common interface
# ---------------------------------------------------------------------------

class _SpectrometerBase:
    """Shared behaviour / interface for the real and simulated devices."""

    model = "unknown"
    serial_number = "unknown"
    saturation_counts = SATURATION_COUNTS
    integration_limits_us = FALLBACK_INTEGRATION_LIMITS_US

    def __init__(self):
        self._lock = threading.RLock()
        self._integration_us = DEFAULT_INTEGRATION_US
        self._wavelengths = None
        self.notes = []          # non-fatal messages worth showing the user

    # -- lifecycle ---------------------------------------------------------
    def open(self):
        raise NotImplementedError

    def close(self):
        pass

    @property
    def is_open(self):
        raise NotImplementedError

    # -- axis --------------------------------------------------------------
    @property
    def wavelengths(self):
        if self._wavelengths is None:
            raise SpectrometerError("device is not open")
        return self._wavelengths

    @property
    def pixels(self):
        return int(len(self.wavelengths))

    # -- integration time --------------------------------------------------
    @property
    def integration_time_us(self):
        return self._integration_us

    def set_integration_time_us(self, micros):
        lo, hi = self.integration_limits_us
        micros = int(round(float(micros)))
        micros = max(lo, min(hi, micros))
        self._apply_integration_time(micros)
        self._integration_us = micros
        return micros

    def _apply_integration_time(self, micros):
        raise NotImplementedError

    # -- acquisition -------------------------------------------------------
    def read(self, correct_dark=False, correct_nonlinearity=False):
        raise NotImplementedError

    # -- description -------------------------------------------------------
    def info(self):
        wl = self.wavelengths
        return {
            "model": self.model,
            "serial_number": self.serial_number,
            "pixels": int(len(wl)),
            "wavelength_min_nm": float(np.nanmin(wl)),
            "wavelength_max_nm": float(np.nanmax(wl)),
            "integration_time_us": int(self._integration_us),
            "integration_min_us": int(self.integration_limits_us[0]),
            "integration_max_us": int(self.integration_limits_us[1]),
            "saturation_counts": float(self.saturation_counts),
        }

    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ---------------------------------------------------------------------------
# The real device
# ---------------------------------------------------------------------------

class USB4000(_SpectrometerBase):
    """
    One USB4000 (or any other seabreeze-supported spectrometer).

    ``device`` may be a seabreeze device object from :func:`list_spectrometers`,
    a serial number string, or None for "the first one found".
    """

    def __init__(self, device=None):
        super().__init__()
        self._device = device
        self._spec = None
        self._discard_next = False
        self._corrections_checked = False
        self._dark_correction_ok = True
        self._nonlinearity_correction_ok = True

    # -- lifecycle ---------------------------------------------------------
    def open(self):
        import seabreeze.spectrometers as sb

        with self._lock:
            if self._spec is not None:
                return self
            try:
                if self._device is None:
                    devices = list_spectrometers()
                    if not devices:
                        raise SpectrometerError(
                            "No spectrometer found. Check the USB connection and that the "
                            "device is bound to a driver seabreeze can use."
                        )
                    self._spec = sb.Spectrometer(devices[0])
                elif isinstance(self._device, str):
                    self._spec = sb.Spectrometer.from_serial_number(self._device)
                else:
                    self._spec = sb.Spectrometer(self._device)
            except SpectrometerError:
                raise
            except Exception as exc:
                raise SpectrometerError(f"could not open spectrometer: {exc}") from exc

            self.model = getattr(self._spec, "model", "unknown")
            self.serial_number = getattr(self._spec, "serial_number", "unknown")
            self._wavelengths = np.asarray(self._spec.wavelengths(), dtype=float)

            # Integration time limits, if the backend exposes them.
            try:
                lo, hi = self._spec.integration_time_micros_limits
                self.integration_limits_us = (int(lo), int(hi))
            except Exception:
                self.integration_limits_us = FALLBACK_INTEGRATION_LIMITS_US

            # Saturation level (USB4000 is 16-bit; ask the device if possible).
            try:
                self.saturation_counts = float(self._spec.max_intensity)
            except Exception:
                self.saturation_counts = SATURATION_COUNTS

            self.set_integration_time_us(self._integration_us)
        return self

    def close(self):
        with self._lock:
            if self._spec is not None:
                try:
                    self._spec.close()
                except Exception:
                    pass
                self._spec = None

    @property
    def is_open(self):
        return self._spec is not None

    # -- integration time --------------------------------------------------
    def _apply_integration_time(self, micros):
        with self._lock:
            if self._spec is None:
                return
            try:
                self._spec.integration_time_micros(micros)
            except Exception as exc:
                raise SpectrometerError(f"could not set integration time: {exc}") from exc
            # The spectrometer pipelines frames: the next one out was already
            # being integrated at the OLD time, so it has to be thrown away
            # or every reading after a change reports the previous exposure.
            self._discard_next = True

    # -- acquisition -------------------------------------------------------
    def read(self, correct_dark=False, correct_nonlinearity=False):
        """
        One spectrum of detector counts.

        The electric-dark and nonlinearity corrections are applied by the
        device/backend when available. If this device does not support one of
        them, it is disabled, a note is recorded and acquisition continues.
        """
        with self._lock:
            if self._spec is None:
                raise SpectrometerError("device is not open")

            want_dark = bool(correct_dark) and self._dark_correction_ok
            want_nl = bool(correct_nonlinearity) and self._nonlinearity_correction_ok

            if self._discard_next:
                # Drop the stale frame from before the integration-time change.
                self._discard_next = False
                try:
                    self._spec.intensities(
                        correct_dark_counts=want_dark, correct_nonlinearity=want_nl)
                except Exception:
                    pass

            try:
                data = self._spec.intensities(
                    correct_dark_counts=want_dark,
                    correct_nonlinearity=want_nl,
                )
            except Exception as exc:
                # Unsupported correction? Find out which, disable it, retry once.
                if want_dark or want_nl:
                    if want_dark and not self._probe_correction(dark=True):
                        self._dark_correction_ok = False
                        self.notes.append(
                            "this device does not support the electric-dark correction"
                        )
                    if want_nl and not self._probe_correction(nonlinearity=True):
                        self._nonlinearity_correction_ok = False
                        self.notes.append(
                            "this device does not support the nonlinearity correction"
                        )
                    try:
                        data = self._spec.intensities(
                            correct_dark_counts=bool(correct_dark) and self._dark_correction_ok,
                            correct_nonlinearity=bool(correct_nonlinearity)
                            and self._nonlinearity_correction_ok,
                        )
                    except Exception as exc2:
                        raise SpectrometerError(_read_error(exc2)) from exc2
                else:
                    raise SpectrometerError(_read_error(exc)) from exc

            return np.asarray(data, dtype=float)

    def _probe_correction(self, dark=False, nonlinearity=False):
        """True if the device accepts the named correction on its own."""
        try:
            self._spec.intensities(
                correct_dark_counts=bool(dark),
                correct_nonlinearity=bool(nonlinearity),
            )
            return True
        except Exception:
            return False

    def take_notes(self):
        """Return and clear any accumulated non-fatal notes."""
        notes, self.notes = list(self.notes), []
        return notes


# ---------------------------------------------------------------------------
# A simulated device, for working on the GUI with no hardware attached
# ---------------------------------------------------------------------------

class SimulatedUSB4000(_SpectrometerBase):
    """
    Stand-in for a USB4000: 3648 pixels over 200-1100 nm.

    Produces a broadband lamp-like spectrum with photon and read noise, a
    slow intensity drift, and two absorbance features near 434 and 578 nm so
    the dark / reference / absorbance path has something to show.
    """

    model = "USB4000 (simulated)"
    serial_number = "SIM0001"
    integration_limits_us = (10, 65_535_000)

    def __init__(self, device=None, pixels=3648, with_features=True):
        super().__init__()
        self._open = False
        self._n = int(pixels)
        self._with_features = bool(with_features)
        self._t0 = time.time()
        self._rng = np.random.default_rng(12345)

        # What is standing in the beam, so a single-beam absorbance workflow
        # can be run through with no hardware attached. Defaults reproduce
        # the original behaviour: lamp on, absorbing sample in place.
        self.lamp_blocked = False      # True -> a dark frame
        self.sample_in_beam = True     # False -> a featureless blank

    def open(self):
        with self._lock:
            self._wavelengths = np.linspace(200.0, 1100.0, self._n)
            self._open = True
            self._t0 = time.time()
        return self

    def close(self):
        with self._lock:
            self._open = False

    @property
    def is_open(self):
        return self._open

    def _apply_integration_time(self, micros):
        return None

    def _lamp(self, wl):
        """Smooth tungsten-ish envelope, zero below ~340 nm."""
        env = np.exp(-0.5 * ((wl - 720.0) / 230.0) ** 2)
        env *= 1.0 / (1.0 + np.exp(-(wl - 350.0) / 18.0))
        env *= 1.0 / (1.0 + np.exp((wl - 1030.0) / 25.0))
        return env

    def read(self, correct_dark=False, correct_nonlinearity=False):
        with self._lock:
            if not self._open:
                raise SpectrometerError("device is not open")
            wl = self._wavelengths
            integ_ms = self._integration_us / 1000.0

            drift = 1.0 + 0.02 * np.sin((time.time() - self._t0) / 9.0)
            scale = 46000.0 * drift * min(1.0, integ_ms / 100.0)
            signal = scale * self._lamp(wl)

            if self.lamp_blocked:
                # Only the pedestal and its noise are left, which is what a
                # dark frame is.
                signal = np.zeros_like(wl)
            elif self._with_features and self.sample_in_beam:
                # Two Gaussian absorbance bands, slowly varying in depth.
                phase = 0.5 + 0.45 * np.sin((time.time() - self._t0) / 15.0)
                a434 = 0.45 * (1.0 - phase) * np.exp(-0.5 * ((wl - 434.0) / 11.0) ** 2)
                a578 = 0.55 * phase * np.exp(-0.5 * ((wl - 578.0) / 14.0) ** 2)
                signal *= 10.0 ** (-(a434 + a578))

            dark_offset = 1180.0
            shot = self._rng.normal(0.0, np.sqrt(np.maximum(signal, 1.0)) * 0.6)
            read_noise = self._rng.normal(0.0, 12.0, size=wl.size)
            counts = signal + dark_offset + shot + read_noise

            if correct_dark:
                counts = counts - dark_offset

            counts = np.clip(counts, 0.0, self.saturation_counts)

            # Pretend to take as long as the real thing would, but never
            # stall the GUI for more than a moment.
            time.sleep(min(0.25, max(0.001, integ_ms / 1000.0)))
            return counts


# ---------------------------------------------------------------------------
# Convenience
# ---------------------------------------------------------------------------

def open_spectrometer(device=None, simulated=False):
    """Open the real device, or a simulated one when *simulated* is True."""
    spec = SimulatedUSB4000(device) if simulated else USB4000(device)
    spec.open()
    return spec


def describe_devices():
    """Human readable one-liners for everything seabreeze can see."""
    out = []
    for d in list_spectrometers():
        model = getattr(d, "model", "?")
        serial = getattr(d, "serial_number", "?")
        out.append(f"{model}  ({serial})")
    return out


if __name__ == "__main__":
    # Quick command-line check, mirroring the original notebook.
    #   python usb4000.py                        use whichever backend loads
    #   python usb4000.py --backend pyseabreeze  force a backend
    import argparse

    _parser = argparse.ArgumentParser(description="USB4000 connection check")
    _parser.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "cseabreeze", "pyseabreeze"],
        help="seabreeze backend to use",
    )
    _args = _parser.parse_args()
    if _args.backend != "auto":
        try:
            use_backend(_args.backend)
        except SpectrometerError as exc:
            print(exc)

    print(diagnostics())
    print()
    try:
        found = describe_devices()
    except SpectrometerError as exc:
        print(exc)
        found = []
    print(f"Connected spectrometers: {found if found else '[]'}")
    if not found:
        print("No spectrometer found - opening the simulated device instead.")
    spec = open_spectrometer(simulated=not found)
    try:
        print(f"Model        : {spec.model}")
        print(f"Serial       : {spec.serial_number}")
        print(f"Pixels       : {spec.pixels}")
        wl = spec.wavelengths
        print(f"Range        : {wl[0]:.1f} - {wl[-1]:.1f} nm")
        spec.set_integration_time_us(100_000)
        y = spec.read()
        print(f"Peak         : {wl[int(np.argmax(y))]:.1f} nm at {y.max():.0f} counts")
        for i in range(0, spec.pixels, spec.pixels // 8):
            print(f"  {wl[i]:8.2f} nm : {y[i]:9.1f}")
    finally:
        spec.close()
