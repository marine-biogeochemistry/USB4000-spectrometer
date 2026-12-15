"""
USB4000_abs_gui.py - PC GUI for single-beam absorbance on the USB4000
=============================================================================

PySide6 GUI laid out like pH_TA_gui_spec_pyside6.py: a tabified-dock
QMainWindow with a fixed connection toolbar across the top, control panels
tabbed down the left, the spectra panel docked right, and the status log in
its own frame below the tabs. Every panel can be floated, closed and restored
from the View menu.

This is the dual-beam program's layout applied to a single-beam instrument,
with the carbspec side left out. There is no pH or alkalinity here - it
measures and plots absorbance, and reports it at whatever bands you name.

Single beam means dark, reference and sample are three measurements down the
same light path rather than two beams at once, so there is one integration
time instead of a pair and no normalisation plot:

    A = -log10( (sample - dark) / (reference - dark) )

GUI_VERSION = 1.6 - auto exposure says what it needs before it runs: lamp
                  on, blank in the beam, dark afterwards. It measures light,
                  so starting it with the lamp off could only ever report
                  that there was none - and the dark prompt, which fires when
                  the exposure settles, was never reached
GUI_VERSION = 1.5 - auto exposure solves the detector's straight line
                  instead of guessing a dark floor. Peak counts are pedestal
                  + (dark current + photons) x time, so two unsaturated
                  exposures give the slope AND the intercept; the intercept
                  is the floor, measured rather than assumed. Guessing it
                  from the spectrum failed because with the lamp on the
                  lowest pixels carry stray light, not dark - the same
                  2000 ms exposure read a "floor" of 2565 counts dark and
                  18333 counts lit. The dark is then offered as soon as the
                  exposure settles, since a dark belongs to one exposure
GUI_VERSION = 1.4 - a failed read releases the spectrometer instead of
                  holding a dead handle. A read that times out leaves the
                  device claimed but unusable, which stopped this program and
                  any other from finding it again until it was replugged -
                  and looked like the instrument dropping off by itself
GUI_VERSION = 1.3 - auto exposure works on the light rather than on the raw
                  peak. The detector sits on a pedestal of ~1300 counts, so
                  scaling on the raw peak chased the dark floor, wound the
                  exposure up to tens of seconds and timed the USB read out;
                  it now measures peak-above-floor, stops at 2 s and says
                  when no light is reaching the detector. A frame is also
                  discarded after any integration-time change, because the
                  next one out was integrated at the old time
GUI_VERSION = 1.2 - Help and About, with the help file found inside a
                  packaged build as well as beside the script, and an Exit
                  button on the connection bar
GUI_VERSION = 1.1 - laid out like the dual-beam program: dock tabs along the
                  top, the controls in two columns instead of one tall
                  stack, and the band numbers moved out of the sidebar into
                  Raw counts / Measurement tables under the plots. Window
                  icon, and build_abs_gui.bat for a standalone exe
GUI_VERSION = 1.0 - first version. The dual-beam GUI's Spectra panel and its
                  Calibration && Exposure controls, reduced to one beam:
                  Grab dark / reference / sample, auto integration time to
                  65 % of full scale, and band markers that can be moved
                  rather than fixed at mCP's 434 / 578 / 690 nm

Spectrometer side lives in usb4000.py, shared with USB4000_monitor_gui.py -
that one is for watching and logging a live spectrum, this one is for working
out an absorbance.

Run with:
    python USB4000_abs_gui.py
    python USB4000_abs_gui.py --simulate
    python USB4000_abs_gui.py --backend pyseabreeze

Requires: PySide6, matplotlib, numpy, seabreeze

Author: Michael Ellwood
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime

import numpy as np

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt, QObject, QThread, QTimer, Signal, Slot

import matplotlib

matplotlib.use("QtAgg")
from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg as FigureCanvas
from matplotlib.backends.backend_qtagg import NavigationToolbar2QT as NavToolbar
from matplotlib.figure import Figure

import usb4000
from usb4000 import (
    BackendLockedError,
    SimulatedUSB4000,
    SpectrometerError,
    USB4000,
    boxcar,
)

GUI_VERSION = 1.6
APP_NAME = "USB4000 single-beam absorbance"


def icon_path():
    """
    The .ico beside this script, or the copy inside a PyInstaller bundle.

    Returns None when neither is there, so running from a bare checkout
    without the icon still works.
    """
    base = getattr(sys, "_MEIPASS",
                   os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(base, "abs_icon.ico")
    return path if os.path.exists(path) else None

# The mCP bands the dual-beam program uses, as starting values only - every
# one of them is editable here, because nothing in this GUI is tied to a dye.
DEFAULT_BAND1_NM = 434.0
DEFAULT_BAND2_NM = 578.0
DEFAULT_BASELINE_NM = 690.0
DEFAULT_BAND_HALFWIDTH_NM = 1.0

# Auto-exposure aims here, the same target as the dual-beam program: high
# enough to use the ADC's range, far enough from full scale to leave room for
# a brighter sample.
AUTO_EXPOSURE_TARGET = 0.65

# Auto exposure will not go past this. seabreeze waits (integration time +
# 1 s) for a spectrum, so a longer exposure is simply a read that times out.
AUTO_EXPOSURE_MAX_MS = 2000.0

# Past this a manual integration time is worth a word of warning, for the
# same reason.
LONG_EXPOSURE_WARN_MS = 5000.0

_MONO = None


def mono_font(size=9, bold=False):
    global _MONO
    if _MONO is None:
        f = QtGui.QFont("Consolas", 9)
        if not f.exactMatch():
            f = QtGui.QFont("Courier New", 9)
        f.setStyleHint(QtGui.QFont.StyleHint.Monospace)
        _MONO = f
    out = QtGui.QFont(_MONO)
    out.setPointSize(size)
    out.setBold(bold)
    return out


def grey_note(text):
    """The small grey explanatory line the dual-beam panels open with."""
    label = QtWidgets.QLabel(text)
    label.setWordWrap(True)
    label.setStyleSheet("color: grey;")
    label.setFont(QtGui.QFont("Arial", 8))
    return label


def band_value(wavelengths, values, centre_nm, half_width_nm):
    """
    Mean of *values* over centre +/- half_width.

    Averaging a band rather than reading one pixel is what makes a number off
    a 3840-pixel detector worth quoting; a single pixel carries its own noise
    and its own bad-pixel risk. Falls back to the nearest pixel when the
    window catches nothing.
    """
    if wavelengths is None or values is None:
        return float("nan")
    wavelengths = np.asarray(wavelengths, dtype=float)
    values = np.asarray(values, dtype=float)
    mask = np.abs(wavelengths - centre_nm) <= max(0.0, half_width_nm)
    mask &= np.isfinite(values)
    if not mask.any():
        index = int(np.argmin(np.abs(wavelengths - centre_nm)))
        return float(values[index])
    return float(np.mean(values[mask]))


def absorbance(dark, reference, sample, min_reference_fraction=0.01):
    """
    Single-beam absorbance, with the dark taken off both sides.

    Pixels where the reference has no light left, or the sample reads at or
    below the dark floor, give no absorbance at all rather than a number that
    looks real - hence nan instead of inf.

    *min_reference_fraction* drops pixels where the reference carries less
    than that fraction of its own peak. Outside the lamp's range the
    numerator and denominator are both noise about zero, and their ratio is
    noise of order one: left in, it swamps the y-axis and poisons any band
    average that reaches into it.
    """
    if dark is None:
        dark = 0.0
    num = np.asarray(sample, dtype=float) - dark
    den = np.asarray(reference, dtype=float) - dark
    usable = den > 1e-9
    if min_reference_fraction > 0.0 and usable.any():
        usable &= den >= min_reference_fraction * float(np.nanmax(den[usable]))
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(usable & (num > 0.0), num / den, np.nan)
        return -np.log10(ratio)


# ---------------------------------------------------------------------------
# Plots
# ---------------------------------------------------------------------------

class SpectraCanvas(FigureCanvas):
    """Side by side: the three raw spectra, and the absorbance worked from them."""

    def __init__(self, parent=None):
        fig = Figure(figsize=(9.0, 4.0), layout="constrained")
        super().__init__(fig)
        self.setParent(parent)

        self.ax_raw = fig.add_subplot(1, 2, 1)
        self.ax_abs = fig.add_subplot(1, 2, 2)

        for ax, title, ylab in (
            (self.ax_raw, "Raw spectra", "Counts"),
            (self.ax_abs, "Absorbance spectrum", "Absorbance (AU)"),
        ):
            ax.set_title(title, fontsize=10, fontweight="bold")
            ax.set_xlabel("Wavelength (nm)", fontsize=9)
            ax.set_ylabel(ylab, fontsize=9)
            ax.grid(True, alpha=0.3)
            ax.tick_params(labelsize=8)

        self.l_dark, = self.ax_raw.plot([], [], lw=1.0, color="0.35", label="Dark")
        self.l_ref, = self.ax_raw.plot([], [], lw=1.2, color="tab:blue",
                                       label="Reference")
        self.l_smp, = self.ax_raw.plot([], [], lw=1.2, color="tab:red",
                                       label="Sample")
        # The live trace is the one you watch while setting the exposure. It
        # is kept out of the legend until it is actually running, so the
        # legend does not advertise a line that is not drawn.
        self.l_live, = self.ax_raw.plot([], [], lw=0.9, color="tab:green",
                                        ls="--", label="_nolegend_")
        self.l_live.set_visible(False)
        self.ax_raw.legend(fontsize=7, loc="upper left", framealpha=0.85)

        self.l_abs, = self.ax_abs.plot([], [], lw=1.2, color="tab:purple")

        # The band markers move when the band boxes are changed, so the lines
        # are kept rather than drawn and forgotten.
        self._band_marks = []
        for wl, colour in ((DEFAULT_BAND1_NM, "tab:blue"),
                           (DEFAULT_BAND2_NM, "tab:orange"),
                           (DEFAULT_BASELINE_NM, "0.5")):
            self._band_marks.append(
                self.ax_abs.axvline(wl, color=colour, ls="--", lw=0.9,
                                    alpha=0.8, label="{:.0f} nm".format(wl)))
        self._band_legend()

        # None = follow the data. A tuple clips both plots to it.
        self._xlim = None
        self._placeholder = self.ax_raw.text(
            0.5, 0.5, "no data yet", ha="center", va="center",
            transform=self.ax_raw.transAxes, color="0.6", fontsize=9)

    def _band_legend(self):
        self.ax_abs.legend(handles=self._band_marks, fontsize=7,
                           loc="upper right", framealpha=0.85)

    # -- bands -------------------------------------------------------------
    def set_band_wavelengths(self, band1, band2, baseline):
        for line, wl in zip(self._band_marks, (band1, band2, baseline)):
            line.set_xdata([wl, wl])
            line.set_label("{:.0f} nm".format(wl))
        self._band_legend()
        self.draw_idle()

    # -- traces ------------------------------------------------------------
    def set_trace(self, which, wl, counts):
        line = {"dark": self.l_dark, "reference": self.l_ref,
                "sample": self.l_smp, "live": self.l_live}[which]
        if counts is None:
            line.set_data([], [])
            if which == "live":
                line.set_visible(False)
            return
        line.set_data(wl, counts)
        line.set_visible(True)
        self._clear_placeholder()

    def set_absorbance(self, wl, values):
        if values is None:
            self.l_abs.set_data([], [])
        else:
            self.l_abs.set_data(wl, values)
            self._clear_placeholder()

    def rescale(self):
        for ax in (self.ax_raw, self.ax_abs):
            ax.relim()
            ax.autoscale_view()
        self._apply_xlim()
        self.draw_idle()

    # -- x range -----------------------------------------------------------
    def set_x_range(self, lo_hi):
        """Clip both plots to (lo, hi) nm, or None to follow the data again.
        Re-applied after every update, so a new measurement cannot quietly
        undo it."""
        self._xlim = lo_hi
        self._apply_xlim(reset=True)
        self.draw_idle()

    def _apply_xlim(self, reset=False):
        if self._xlim is None:
            if reset:
                for ax in (self.ax_raw, self.ax_abs):
                    # set_xlim() turned x autoscaling off; autoscale_view()
                    # respects that flag, so without re-enabling it the plots
                    # would simply keep the clipped range.
                    ax.set_autoscalex_on(True)
                    ax.relim()
                    ax.autoscale_view(scalex=True, scaley=False)
            return
        lo, hi = self._xlim
        for ax in (self.ax_raw, self.ax_abs):
            ax.set_xlim(lo, hi)

    def _clear_placeholder(self):
        if self._placeholder is not None:
            try:
                self._placeholder.remove()
            except Exception:
                pass
            self._placeholder = None


# ---------------------------------------------------------------------------
# Acquisition, in its own thread
# ---------------------------------------------------------------------------

class AcquisitionWorker(QObject):
    """
    Owns the spectrometer once it is open.

    Grabs, the live preview and the auto-exposure search all run here, so a
    long integration time never freezes the window. The event loop is let
    back in between frames, which is what lets the settings slots below take
    effect part way through a live preview.
    """

    grabbed = Signal(str, object)         # kind, counts
    preview = Signal(object)              # counts
    exposure_result = Signal(float, float, bool)   # ms, peak fraction, ok
    message = Signal(str)
    error = Signal(str)
    busy = Signal(bool)

    def __init__(self, spectrometer, parent=None):
        super().__init__(parent)
        self._spec = spectrometer
        self._scans = 2
        self._boxcar = 0
        self._correct_dark = False
        self._correct_nl = False
        self._previewing = False

    # -- settings ----------------------------------------------------------
    @Slot(dict)
    def apply_settings(self, settings):
        if "scans" in settings:
            self._scans = max(1, int(settings["scans"]))
        if "boxcar" in settings:
            self._boxcar = max(0, int(settings["boxcar"]))
        if "correct_dark" in settings:
            self._correct_dark = bool(settings["correct_dark"])
        if "correct_nonlinearity" in settings:
            self._correct_nl = bool(settings["correct_nonlinearity"])
        if "integration_ms" in settings:
            try:
                micros = self._spec.set_integration_time_us(
                    float(settings["integration_ms"]) * 1000.0)
                self.message.emit(
                    "Integration time set to {:.2f} ms".format(micros / 1000.0))
            except SpectrometerError as exc:
                self.error.emit(str(exc))

    # -- one acquisition ---------------------------------------------------
    def _acquire(self, scans=None):
        scans = self._scans if scans is None else scans
        total = None
        used = 0
        for _ in range(max(1, int(scans))):
            frame = self._spec.read(self._correct_dark, self._correct_nl)
            total = frame if total is None else total + frame
            used += 1
        counts = total / max(1, used)
        if self._boxcar > 0:
            counts = boxcar(counts, self._boxcar)
        return counts

    @Slot(str)
    def grab(self, kind):
        self.busy.emit(True)
        try:
            counts = self._acquire()
        except SpectrometerError as exc:
            self.error.emit(str(exc))
            return
        except Exception as exc:                              # pragma: no cover
            self.error.emit("{} grab failed: {}".format(kind, exc))
            return
        finally:
            self.busy.emit(False)
        self.grabbed.emit(kind, counts)

    # -- live preview ------------------------------------------------------
    @Slot()
    def start_preview(self):
        if self._previewing:
            return
        self._previewing = True
        QTimer.singleShot(0, self._preview_once)

    @Slot()
    def stop_preview(self):
        self._previewing = False

    def _preview_once(self):
        if not self._previewing:
            return
        try:
            counts = self._acquire(scans=1)
        except Exception as exc:
            self._previewing = False
            self.error.emit("live preview stopped: {}".format(exc))
            return
        self.preview.emit(counts)
        if self._previewing:
            QTimer.singleShot(0, self._preview_once)

    # -- auto exposure -----------------------------------------------------
    @staticmethod
    def _next_exposure(points, micros, peak, target, saturated, lo_us, hi_us):
        """
        Where to try next, from the straight line the detector is on.

        Two unsaturated points give slope and intercept, and the answer is
        exact apart from noise. Before there are two, fall back to scaling -
        crude, because it assumes the line goes through the origin, but it
        only has to get close enough to provide the second point.
        """
        def snap(value):
            value = max(lo_us, min(hi_us, value))
            step = 1000.0 if value >= 2000.0 else 100.0
            return max(lo_us, round(value / step) * step)

        if len(points) >= 2:
            (t1, c1), (t2, c2) = points[-2], points[-1]
            if abs(t2 - t1) > 1e-6:
                slope = (c2 - c1) / (t2 - t1)
                if slope > 1e-9:
                    intercept = c1 - slope * t1
                    return snap((target - intercept) / slope)
        if saturated:
            return snap(micros * 0.4)
        if peak > 0.0:
            return snap(micros * target / peak)
        return None

    @Slot(float)
    def auto_expose(self, target_fraction):
        """
        Put the peak near *target_fraction* of full scale.

        Counts at the peak are pedestal + (dark current + photons) x time, a
        straight line in integration time, so two unsaturated exposures give
        its slope and its intercept and the next step is a solve rather than
        a guess. The intercept is the floor, measured instead of assumed -
        which matters because with the lamp on the lowest pixels carry stray
        light, not dark, so any floor guessed from the spectrum itself is
        wrong by however much light is scattered in the system.
        """
        was_previewing = self._previewing
        self._previewing = False
        self.busy.emit(True)
        saturation = float(getattr(self._spec, "saturation_counts", 65535.0))
        lo_us, hi_us = self._spec.integration_limits_us
        lo_us = float(lo_us)
        hi_us = min(float(hi_us), AUTO_EXPOSURE_MAX_MS * 1000.0)
        target = target_fraction * saturation
        start_us = float(self._spec.integration_time_us)
        micros = max(lo_us, min(hi_us, start_us))

        points = []                  # unsaturated (integration time us, peak)
        ok = False
        peak = float("nan")
        wanted_us = None
        try:
            for _ in range(7):
                self._spec.set_integration_time_us(micros)
                counts = self._acquire(scans=1)
                peak = float(np.nanmax(counts))
                saturated = peak >= 0.995 * saturation
                self.message.emit(
                    "Auto exposure: {:.2f} ms -> peak {:.0f} counts ({:.0f} % "
                    "of full scale){}".format(
                        micros / 1000.0, peak, 100.0 * peak / saturation,
                        "  SATURATED" if saturated else ""))

                if not saturated:
                    points.append((micros, peak))
                    if 0.80 * target <= peak <= 1.12 * target:
                        ok = True
                        break

                nxt = self._next_exposure(points, micros, peak, target,
                                          saturated, lo_us, hi_us)
                if nxt is None:
                    break
                wanted_us = nxt
                if abs(nxt - micros) < max(1.0, 0.01 * micros):
                    break
                micros = nxt

            if not ok:
                if peak >= 0.995 * saturation and micros <= lo_us * 1.001:
                    self.message.emit(
                        "Auto exposure: still saturated at {:.2f} ms, the "
                        "shortest this spectrometer allows. There is too much "
                        "light - stop down the source or add a filter."
                        .format(lo_us / 1000.0))
                elif wanted_us is not None and wanted_us >= hi_us * 0.999:
                    self.message.emit(
                        "Auto exposure: {:.0f} ms is the longest it will try, "
                        "and the peak only reached {:.0f} % of full scale. The "
                        "light is too dim. If the lamp was off, that is the "
                        "reason - auto exposure needs it on. Otherwise check "
                        "it is warmed up, the shutter is open and the fibre "
                        "is seated."
                        .format(hi_us / 1000.0, 100.0 * peak / saturation))
            micros = float(self._spec.set_integration_time_us(micros))
        except SpectrometerError as exc:
            self.error.emit(str(exc))
            return
        except Exception as exc:                              # pragma: no cover
            self.error.emit("auto exposure failed: {}".format(exc))
            return
        finally:
            self.busy.emit(False)
        self.exposure_result.emit(micros / 1000.0, peak / saturation, ok)
        if was_previewing:
            self.start_preview()


HELP_FILE_NAME = "USB4000_abs_help.txt"

HELP_FALLBACK = """\
USB4000 SINGLE-BEAM ABSORBANCE - short help
===========================================

The full help file ({name}) was not found beside the program.

Measurement
    Three grabs down the same light path, all at the same integration time:
        Grab dark       lamp off or blocked
        Grab reference  blank in the beam, lamp on
        Grab sample     sample in the beam, lamp on
    giving  A = -log10( (sample - dark) / (reference - dark) ).

Exposure
    The USB4000 has no gain stage, so signal level is integration time.
    Auto Integration Time aims for 65 % of full scale - run it with the
    blank in the beam before taking any spectra. Changing the integration
    time afterwards invalidates the dark and the reference.

Bands
    Band 1, Band 2 and a baseline, read as the mean over centre +/- the
    half-width. The defaults are mCP's 434 / 578 / 690 nm but nothing here
    is tied to a dye.

Nothing found
    Press Diagnostics. On Windows the spectrometer must be bound to a
    WinUSB driver; pyseabreeze works with the NI-VISA binding in place,
    cseabreeze needs seabreeze's own OOI_USB4000.inf.
""".format(name=HELP_FILE_NAME)


def help_text():
    """
    The help file, from beside the script or from inside a frozen bundle.

    Returns (text, path). A packaged build keeps its copy in the bundle
    rather than next to the exe, so both places are tried before falling
    back to the short version built into the program.
    """
    # A copy beside the exe wins over the bundled one, so the help can be
    # edited on a machine that only has the packaged build.
    places = []
    if getattr(sys, "frozen", False):
        places.append(os.path.dirname(os.path.abspath(sys.executable)))
    places.append(os.path.dirname(os.path.abspath(__file__)))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        places.append(meipass)
    for folder in places:
        path = os.path.join(folder, HELP_FILE_NAME)
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    return fh.read(), path
            except OSError:
                continue
    return HELP_FALLBACK, None


def _module_version(name):
    try:
        module = __import__(name)
        return getattr(module, "__version__", "installed")
    except Exception:
        return "not installed"


class HelpDialog(QtWidgets.QDialog):
    """The help file, shown without leaving the program."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("{} - help".format(APP_NAME))
        self.resize(920, 700)
        icon = icon_path()
        if icon:
            self.setWindowIcon(QtGui.QIcon(icon))

        text, path = help_text()
        layout = QtWidgets.QVBoxLayout(self)
        view = QtWidgets.QPlainTextEdit()
        view.setReadOnly(True)
        view.setFont(mono_font(9))
        # The help is laid out in columns, so wrapping it would scramble it.
        view.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        view.setPlainText(text)
        layout.addWidget(view)

        footer = QtWidgets.QHBoxLayout()
        source = QtWidgets.QLabel(
            path if path else
            "{} not found - showing the short built-in version.".format(
                HELP_FILE_NAME))
        source.setStyleSheet("color: grey;")
        source.setFont(QtGui.QFont("Arial", 8))
        footer.addWidget(source, 1)
        close = QtWidgets.QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self.accept)
        footer.addWidget(close)
        layout.addLayout(footer)


class AboutDialog(QtWidgets.QDialog):
    """Who made it, which version, and what it is running on."""

    def __init__(self, parent=None, device="not connected", backend=None):
        super().__init__(parent)
        self.setWindowTitle("About {}".format(APP_NAME))
        self.setMinimumWidth(540)
        icon = icon_path()
        if icon:
            self.setWindowIcon(QtGui.QIcon(icon))

        layout = QtWidgets.QVBoxLayout(self)
        top = QtWidgets.QHBoxLayout()
        if icon:
            badge = QtWidgets.QLabel()
            badge.setPixmap(QtGui.QIcon(icon).pixmap(64, 64))
            top.addWidget(badge, 0, Qt.AlignTop)
            top.addSpacing(10)

        body = QtWidgets.QLabel(self._body(device, backend))
        body.setTextFormat(Qt.RichText)
        body.setTextInteractionFlags(Qt.TextBrowserInteraction)
        body.setOpenExternalLinks(True)
        body.setWordWrap(True)
        top.addWidget(body, 1)
        layout.addLayout(top)

        buttons = QtWidgets.QHBoxLayout()
        buttons.addStretch(1)
        close = QtWidgets.QPushButton("Close")
        close.setDefault(True)
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        layout.addLayout(buttons)

    @staticmethod
    def _body(device, backend):
        try:
            import seabreeze

            sb = getattr(seabreeze, "__version__", "installed")
        except Exception:
            sb = "not installed"
        rows = (
            ("Python", sys.version.split()[0]),
            ("PySide6", _module_version("PySide6")),
            ("matplotlib", _module_version("matplotlib")),
            ("numpy", _module_version("numpy")),
            ("seabreeze", "{}{}".format(
                sb, " ({})".format(backend) if backend else "")),
            ("Spectrometer", device),
        )
        table = "".join(
            "<tr><td style='color:#666;padding-right:12px'>{}</td>"
            "<td>{}</td></tr>".format(k, v) for k, v in rows)
        return (
            "<p><b style='font-size:13pt'>{app}</b><br>"
            "Version {ver}</p>"
            "<p>Single-beam absorbance on the Ocean Optics USB4000. "
            "Dark, reference and sample are measured down the same light "
            "path and combined as "
            "<i>A</i> = &minus;log<sub>10</sub>((sample &minus; dark) / "
            "(reference &minus; dark)).</p>"
            "<p><b>Conceived and directed by Michael Ellwood</b><br>"
            "Australian National University<br>"
            "The code was written by Claude (Anthropic) to his design "
            "and direction.</p>"
            "<table>{table}</table>"
        ).format(app=APP_NAME, ver=GUI_VERSION, table=table)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QtWidgets.QMainWindow):

    requestSettings = Signal(dict)
    requestGrab = Signal(str)
    requestPreviewStart = Signal()
    requestPreviewStop = Signal()
    requestAutoExposure = Signal(float)

    def __init__(self, simulate=False, backend="auto", parent=None):
        super().__init__(parent)
        self.setWindowTitle("{} - v{}".format(APP_NAME, GUI_VERSION))
        self.resize(1360, 820)
        icon = icon_path()
        if icon:
            self.setWindowIcon(QtGui.QIcon(icon))

        self._settings = QtCore.QSettings("ANU-Ellwood", "USB4000-Absorbance")
        self._simulate_default = bool(simulate)
        self._backend = backend

        self._spec = None
        self._thread = None
        self._worker = None
        self._devices = []

        self._wavelengths = None
        self._dark = None
        self._reference = None
        self._sample = None
        self._absorbance = None
        self._previewing = False
        self._last_live = None
        self._dark_after_exposure = False

        self._build_ui()
        self._set_connected(False)
        self._restore_spec_xrange()
        QTimer.singleShot(100, self.scan_devices)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        # Collapse the central widget so the left and right docks meet with
        # no dead strip between them.
        dummy = QtWidgets.QWidget()
        dummy.setMaximumWidth(0)
        self.setCentralWidget(dummy)

        self._conn_toolbar = QtWidgets.QToolBar("Connection", self)
        self._conn_toolbar.setObjectName("conn_toolbar")
        self._conn_toolbar.setMovable(False)
        self._conn_toolbar.setFloatable(False)
        self._conn_toolbar.addWidget(self._build_connection_bar())
        self.addToolBar(Qt.TopToolBarArea, self._conn_toolbar)

        # Tabs along the top of each dock area, as in the dual-beam program;
        # Qt's default puts them underneath.
        self.setTabPosition(Qt.LeftDockWidgetArea, QtWidgets.QTabWidget.North)
        self.setTabPosition(Qt.RightDockWidgetArea, QtWidgets.QTabWidget.North)

        left_features = (QtWidgets.QDockWidget.DockWidgetMovable |
                         QtWidgets.QDockWidget.DockWidgetFloatable |
                         QtWidgets.QDockWidget.DockWidgetClosable)

        def make_dock(title, obj_name, widget):
            dock = QtWidgets.QDockWidget(title, self)
            dock.setObjectName(obj_name)
            scroll = QtWidgets.QScrollArea()
            scroll.setWidget(widget)
            scroll.setWidgetResizable(True)
            scroll.setMinimumWidth(min(560, widget.sizeHint().width() + 24))
            dock.setWidget(scroll)
            dock.setAllowedAreas(Qt.LeftDockWidgetArea)
            dock.setFeatures(left_features)
            self.addDockWidget(Qt.LeftDockWidgetArea, dock)
            return dock

        self._exposure_dock = make_dock("Calibration && Exposure", "exposure_dock",
                                        self._build_exposure_tab())

        # Status log goes in its own frame below the tab group, so it is
        # always visible rather than hidden behind whichever tab is up.
        self._status_dock = QtWidgets.QDockWidget("Status Log", self)
        self._status_dock.setObjectName("status_dock")
        self._status_dock.setWidget(self._build_status_strip())
        self._status_dock.setFeatures(left_features)
        self._status_dock.setAllowedAreas(
            Qt.BottomDockWidgetArea | Qt.TopDockWidgetArea |
            Qt.LeftDockWidgetArea | Qt.RightDockWidgetArea)
        self.addDockWidget(Qt.LeftDockWidgetArea, self._status_dock)
        self.splitDockWidget(self._exposure_dock, self._status_dock, Qt.Vertical)

        self._files_dock = make_dock("Save", "files_dock",
                                     self._build_files_tab())
        self.tabifyDockWidget(self._exposure_dock, self._files_dock)
        self._exposure_dock.raise_()

        self._plot_dock = QtWidgets.QDockWidget("Spectra", self)
        self._plot_dock.setObjectName("plot_dock")
        self._plot_dock.setWidget(self._build_spectra_panel())
        self._plot_dock.setFeatures(
            QtWidgets.QDockWidget.DockWidgetMovable |
            QtWidgets.QDockWidget.DockWidgetFloatable |
            QtWidgets.QDockWidget.DockWidgetClosable)
        self.addDockWidget(Qt.RightDockWidgetArea, self._plot_dock)

        self._build_menus()
        # Qt gives a fresh dock whatever width the layout can spare, which
        # for a two-column panel means a sliver with every label clipped.
        self.resizeDocks([self._exposure_dock], [548], Qt.Horizontal)
        self.resizeDocks([self._exposure_dock, self._status_dock],
                         [580, 230], Qt.Vertical)
        self.statusBar().showMessage("ready")

    # -- connection bar ----------------------------------------------------
    def _build_connection_bar(self):
        bar = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(bar)
        row.setContentsMargins(4, 2, 4, 2)

        row.addWidget(QtWidgets.QLabel("Backend:"))
        self.cmb_backend = QtWidgets.QComboBox()
        self.cmb_backend.addItems(["auto", "cseabreeze", "pyseabreeze"])
        if self._backend in ("cseabreeze", "pyseabreeze"):
            self.cmb_backend.setCurrentText(self._backend)
        self.cmb_backend.setToolTip(
            "auto asks each backend what it can see before committing to\n"
            "one. seabreeze fixes its backend the first time it is used, so\n"
            "changing this later means restarting the program.")
        row.addWidget(self.cmb_backend)

        self.chk_simulate = QtWidgets.QCheckBox("Simulated")
        self.chk_simulate.setChecked(self._simulate_default)
        self.chk_simulate.setToolTip(
            "Work without hardware attached, against a synthetic spectrum.")
        row.addWidget(self.chk_simulate)

        row.addWidget(QtWidgets.QLabel("Device:"))
        self.cmb_device = QtWidgets.QComboBox()
        self.cmb_device.setMinimumWidth(200)
        row.addWidget(self.cmb_device)

        self.btn_scan = QtWidgets.QPushButton("Rescan")
        self.btn_scan.clicked.connect(self.scan_devices)
        self.btn_connect = QtWidgets.QPushButton("Connect")
        self.btn_connect.clicked.connect(self.toggle_connection)
        self.btn_diag = QtWidgets.QPushButton("Diagnostics")
        self.btn_diag.setToolTip(
            "What is installed, which backend is loaded, and what it sees.")
        self.btn_diag.clicked.connect(self.show_diagnostics)
        for b in (self.btn_scan, self.btn_connect, self.btn_diag):
            row.addWidget(b)

        row.addSpacing(10)
        self.lbl_device = QtWidgets.QLabel("not connected")
        self.lbl_device.setFont(mono_font())
        row.addWidget(self.lbl_device)
        row.addStretch(1)

        self.btn_help = QtWidgets.QPushButton("Help")
        self.btn_help.setToolTip("How to use this program (F1).")
        self.btn_help.clicked.connect(self.show_help)
        row.addWidget(self.btn_help)
        self.btn_exit = QtWidgets.QPushButton("Exit")
        self.btn_exit.setToolTip(
            "Stop the preview, close the spectrometer and quit.")
        self.btn_exit.clicked.connect(self.close)
        row.addWidget(self.btn_exit)
        return bar

    # -- exposure panel ----------------------------------------------------
    def _build_exposure_tab(self):
        """Calibration and exposure, in two columns as in the dual-beam GUI.

        One column of tall groups makes the dock about twice the height it
        needs and pushes the band settings off the bottom behind a scrollbar;
        two columns keep the whole panel in view at once.
        """
        panel = QtWidgets.QWidget()
        cols = QtWidgets.QHBoxLayout(panel)
        cols.setContentsMargins(4, 4, 4, 4)
        col1, col2 = QtWidgets.QWidget(), QtWidgets.QWidget()
        c1, c2 = QtWidgets.QVBoxLayout(col1), QtWidgets.QVBoxLayout(col2)
        for c, lo in ((col1, c1), (col2, c2)):
            c.setMinimumWidth(238)
            c.setMaximumWidth(262)
            lo.setContentsMargins(0, 0, 0, 0)
            lo.setSpacing(6)
        cols.addWidget(col1)
        cols.addWidget(col2)
        cols.addStretch(1)

        # ---- integration time ----
        ge = QtWidgets.QGroupBox("Integration time (replaces gain)")
        el = QtWidgets.QVBoxLayout(ge)
        el.addWidget(grey_note(
            "The USB4000 has no gain stage - signal level is integration "
            "time."))

        eform = QtWidgets.QFormLayout()
        self.sp_exposure = QtWidgets.QDoubleSpinBox()
        self.sp_exposure.setRange(0.01, 60000.0)
        self.sp_exposure.setDecimals(2)
        self.sp_exposure.setSingleStep(1.0)
        self.sp_exposure.setValue(10.0)
        self.sp_exposure.setSuffix(" ms")
        self.sp_avg = QtWidgets.QSpinBox()
        self.sp_avg.setRange(1, 64)
        self.sp_avg.setValue(2)
        self.sp_avg.setToolTip(
            "Frames averaged inside one grab. Noise falls as the square root\n"
            "of this, and the grab takes that many times as long.")
        self.sp_boxcar = QtWidgets.QSpinBox()
        self.sp_boxcar.setRange(0, 25)
        self.sp_boxcar.setValue(0)
        self.sp_boxcar.setToolTip(
            "Moving average across neighbouring pixels, half-width in pixels.\n"
            "0 leaves the spectrum alone. Smoothing across a narrow feature\n"
            "flattens it, so keep this well below the width of your bands.")
        eform.addRow("Integration time:", self.sp_exposure)
        eform.addRow("Avg frames:", self.sp_avg)
        eform.addRow("Boxcar half-width:", self.sp_boxcar)
        el.addLayout(eform)

        self.btn_set_exposure = QtWidgets.QPushButton(
            "Set Integration Time / Averaging")
        self.btn_set_exposure.clicked.connect(self.push_settings)
        self.btn_auto_exposure = QtWidgets.QPushButton("Auto Integration Time")
        self.btn_auto_exposure.setToolTip(
            "Walk the integration time until the peak sits near {:.0f} % of\n"
            "saturation, then round to the nearest millisecond.\n"
            "Run this with the reference in the beam, before taking any\n"
            "spectra: changing the integration time afterwards invalidates\n"
            "the dark and the reference, because the dark floor moves with\n"
            "it.".format(100 * AUTO_EXPOSURE_TARGET))
        self.btn_auto_exposure.clicked.connect(self.on_auto_exposure)
        el.addWidget(self.btn_set_exposure)
        el.addWidget(self.btn_auto_exposure)

        self.lbl_exposure = QtWidgets.QLabel("Integration time: --")
        self.lbl_exposure.setFont(mono_font())
        el.addWidget(self.lbl_exposure)
        c1.addWidget(ge)

        # ---- detector corrections ----
        gc = QtWidgets.QGroupBox("Detector corrections")
        cl = QtWidgets.QVBoxLayout(gc)
        cl.addWidget(grey_note(
            "Applied by the device when it supports them. Either is dropped "
            "with a note in the log if this unit does not."))
        self.chk_correct_dark = QtWidgets.QCheckBox("Electric dark correction")
        self.chk_correct_dark.setToolTip(
            "Uses the detector's masked pixels to take the pedestal off every\n"
            "frame. Independent of the dark spectrum you grab, which also\n"
            "carries stray light and dark current.")
        self.chk_correct_nl = QtWidgets.QCheckBox("Nonlinearity correction")
        self.chk_correct_nl.setToolTip(
            "Applies the polynomial stored in the spectrometer's EEPROM.\n"
            "Worth having for absorbance, where the sample and the reference\n"
            "sit at different signal levels.")
        for w in (self.chk_correct_dark, self.chk_correct_nl):
            w.toggled.connect(self.push_settings)
            cl.addWidget(w)
        c1.addWidget(gc)
        c1.addStretch(1)

        # ---- band wavelengths ----
        gb = QtWidgets.QGroupBox("Band wavelengths")
        bl = QtWidgets.QVBoxLayout(gb)
        bl.addWidget(grey_note(
            "Where the absorbance is read off. The defaults are mCP's 434 "
            "and 578 nm against a 690 nm baseline, but nothing here is tied "
            "to a dye - set them to whatever you are measuring."))

        form = QtWidgets.QFormLayout()
        self.sp_band1 = QtWidgets.QDoubleSpinBox()
        self.sp_band2 = QtWidgets.QDoubleSpinBox()
        self.sp_baseline = QtWidgets.QDoubleSpinBox()
        for sp, value in ((self.sp_band1, DEFAULT_BAND1_NM),
                          (self.sp_band2, DEFAULT_BAND2_NM),
                          (self.sp_baseline, DEFAULT_BASELINE_NM)):
            sp.setRange(150.0, 1200.0)
            sp.setDecimals(1)
            sp.setSingleStep(1.0)
            sp.setSuffix(" nm")
            sp.setValue(value)
            sp.setKeyboardTracking(False)
            sp.valueChanged.connect(self.on_bands_changed)
        self.sp_baseline.setToolTip(
            "Subtracted from both bands. It belongs where the sample does not\n"
            "absorb but the lamp still has output - a baseline taken out in\n"
            "the tail of the spectrum is mostly noise.")
        self.sp_halfwidth = QtWidgets.QDoubleSpinBox()
        self.sp_halfwidth.setRange(0.0, 20.0)
        self.sp_halfwidth.setDecimals(1)
        self.sp_halfwidth.setSingleStep(0.5)
        self.sp_halfwidth.setSuffix(" nm")
        self.sp_halfwidth.setValue(DEFAULT_BAND_HALFWIDTH_NM)
        self.sp_halfwidth.setKeyboardTracking(False)
        self.sp_halfwidth.setToolTip(
            "Each band is the mean over centre +/- this. Averaging a few\n"
            "pixels is what makes the number worth quoting; one pixel off a\n"
            "3840-pixel detector carries its own noise.")
        self.sp_halfwidth.valueChanged.connect(self.on_bands_changed)

        self.sp_min_signal = QtWidgets.QDoubleSpinBox()
        self.sp_min_signal.setRange(0.0, 50.0)
        self.sp_min_signal.setDecimals(1)
        self.sp_min_signal.setSingleStep(0.5)
        self.sp_min_signal.setSuffix(" %")
        self.sp_min_signal.setValue(1.0)
        self.sp_min_signal.setKeyboardTracking(False)
        self.sp_min_signal.setToolTip(
            "Pixels where the reference carries less than this fraction of\n"
            "its own peak are left blank instead of being turned into an\n"
            "absorbance. Past the ends of the lamp's range both beams are\n"
            "noise about zero and their ratio is noise of order one, which\n"
            "otherwise swamps the y-axis. 0 keeps every pixel.")
        self.sp_min_signal.valueChanged.connect(self.on_bands_changed)

        form.addRow("Band 1:", self.sp_band1)
        form.addRow("Band 2:", self.sp_band2)
        form.addRow("Baseline:", self.sp_baseline)
        form.addRow("Band half-width:", self.sp_halfwidth)
        form.addRow("Min reference signal:", self.sp_min_signal)
        bl.addLayout(form)
        c2.addWidget(gb)

        # ---- live preview ----
        gl_live = QtWidgets.QGroupBox("Live preview")
        ll = QtWidgets.QVBoxLayout(gl_live)
        ll.addWidget(grey_note(
            "A continuously updated trace on the raw plot, for setting the "
            "exposure and lining the optics up. Not stored, and not used in "
            "the absorbance."))
        self.btn_live = QtWidgets.QPushButton("Start live preview")
        self.btn_live.clicked.connect(self.toggle_preview)
        ll.addWidget(self.btn_live)
        self.lbl_live = QtWidgets.QLabel("Peak: --")
        self.lbl_live.setFont(mono_font())
        ll.addWidget(self.lbl_live)
        c2.addWidget(gl_live)

        # ---- simulation (only shown on the simulated device) ----
        self.grp_sim = QtWidgets.QGroupBox("Simulation")
        sl = QtWidgets.QVBoxLayout(self.grp_sim)
        sl.addWidget(grey_note(
            "What the simulated spectrometer has in front of it, so the "
            "dark / reference / sample sequence can be walked through with "
            "no hardware attached. Hidden once a real device is connected."))
        self.rb_sim_dark = QtWidgets.QRadioButton("Lamp blocked (for the dark)")
        self.rb_sim_blank = QtWidgets.QRadioButton("Blank (for the reference)")
        self.rb_sim_sample = QtWidgets.QRadioButton("Sample - absorbs at 434/578 nm")
        self.rb_sim_blank.setChecked(True)
        for rb in (self.rb_sim_dark, self.rb_sim_blank, self.rb_sim_sample):
            rb.toggled.connect(self.on_sim_state_changed)
            sl.addWidget(rb)
        self.grp_sim.setVisible(False)
        c2.addWidget(self.grp_sim)
        c2.addStretch(1)
        return panel

    @Slot()
    def on_sim_state_changed(self):
        """Point the simulated device at a dark, a blank or a sample."""
        if not isinstance(self._spec, SimulatedUSB4000):
            return
        self._spec.lamp_blocked = self.rb_sim_dark.isChecked()
        self._spec.sample_in_beam = self.rb_sim_sample.isChecked()

    # -- save panel --------------------------------------------------------
    def _build_files_tab(self):
        panel = QtWidgets.QWidget()
        outer = QtWidgets.QVBoxLayout(panel)

        gf = QtWidgets.QGroupBox("Save spectra")
        fl = QtWidgets.QVBoxLayout(gf)
        fl.addWidget(grey_note(
            "One file per measurement: wavelength, the three raw spectra and "
            "the absorbance, with the settings and band values in the header."))

        form = QtWidgets.QFormLayout()
        folder_row = QtWidgets.QHBoxLayout()
        self.ed_folder = QtWidgets.QLineEdit(
            self._settings.value("files/folder", os.getcwd(), type=str))
        btn_folder = QtWidgets.QPushButton("...")
        btn_folder.setMaximumWidth(32)
        btn_folder.clicked.connect(self.choose_folder)
        folder_row.addWidget(self.ed_folder)
        folder_row.addWidget(btn_folder)
        holder = QtWidgets.QWidget()
        holder.setLayout(folder_row)
        form.addRow("Folder:", holder)

        self.ed_sample_name = QtWidgets.QLineEdit("sample")
        self.ed_sample_name.setToolTip(
            "Goes into the file name and the header. Blank falls back to "
            "'spectrum'.")
        form.addRow("Sample name:", self.ed_sample_name)
        self.ed_notes = QtWidgets.QLineEdit()
        self.ed_notes.setToolTip("Free text, written into the file header.")
        form.addRow("Notes:", self.ed_notes)
        fl.addLayout(form)

        self.btn_save = QtWidgets.QPushButton("Save measurement")
        self.btn_save.clicked.connect(self.save_measurement)
        fl.addWidget(self.btn_save)
        self.lbl_saved = QtWidgets.QLabel("nothing saved yet")
        self.lbl_saved.setWordWrap(True)
        fl.addWidget(self.lbl_saved)
        outer.addWidget(gf)

        gc = QtWidgets.QGroupBox("Stored spectra")
        cl = QtWidgets.QVBoxLayout(gc)
        self.lbl_stored = QtWidgets.QLabel("")
        self.lbl_stored.setFont(mono_font())
        cl.addWidget(self.lbl_stored)
        self.btn_clear = QtWidgets.QPushButton("Clear dark, reference and sample")
        self.btn_clear.clicked.connect(self.clear_stored)
        cl.addWidget(self.btn_clear)
        outer.addWidget(gc)

        outer.addStretch(1)
        self._update_stored_label()
        return panel

    # -- spectra panel -----------------------------------------------------
    def _build_spectra_panel(self):
        panel = QtWidgets.QWidget()
        vbox = QtWidgets.QVBoxLayout(panel)

        prow = QtWidgets.QHBoxLayout()
        prow.addWidget(QtWidgets.QLabel("Progress:"))
        self.progress = QtWidgets.QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setMaximumHeight(16)
        prow.addWidget(self.progress, 1)
        vbox.addLayout(prow)

        grp = QtWidgets.QGroupBox("Absorbance and raw spectra")
        gl = QtWidgets.QVBoxLayout(grp)
        self.spectra_canvas = SpectraCanvas(panel)
        toolbar = NavToolbar(self.spectra_canvas, panel)

        row = QtWidgets.QHBoxLayout()
        row.addWidget(toolbar)

        # X range, right beside the toolbar's own zoom tools. Dragging a zoom
        # box is undone by the next measurement; this is re-applied after
        # every update, so it survives a grab.
        row.addSpacing(8)
        row.addWidget(QtWidgets.QLabel("X:"))
        self.sp_spec_xlo = QtWidgets.QDoubleSpinBox()
        self.sp_spec_xhi = QtWidgets.QDoubleSpinBox()
        for sp, v in ((self.sp_spec_xlo, 380.0), (self.sp_spec_xhi, 760.0)):
            sp.setRange(150.0, 1200.0)
            sp.setDecimals(0)
            sp.setSingleStep(10.0)
            sp.setSuffix(" nm")
            sp.setMaximumWidth(84)
            sp.setValue(v)
            sp.valueChanged.connect(lambda _=0: self._on_spec_xrange())
        self.chk_spec_xauto = QtWidgets.QCheckBox("Auto")
        self.chk_spec_xauto.setChecked(True)
        self.chk_spec_xauto.setToolTip(
            "Tick to let the plots follow the data.\n"
            "Untick to hold them to the range on the left - useful for\n"
            "cutting off the ends of the spectrum, where the lamp has no\n"
            "output and the absorbance is pure noise.")
        self.chk_spec_xauto.toggled.connect(lambda _=False: self._on_spec_xrange())
        row.addWidget(self.sp_spec_xlo)
        row.addWidget(QtWidgets.QLabel("-"))
        row.addWidget(self.sp_spec_xhi)
        row.addWidget(self.chk_spec_xauto)

        row.addStretch(1)
        self.btn_spec_ref = QtWidgets.QPushButton("Grab reference")
        self.btn_spec_smp = QtWidgets.QPushButton("Grab sample")
        self.btn_spec_dark = QtWidgets.QPushButton("Grab dark")
        self.btn_spec_ref.setToolTip(
            "A spectrum of the blank, at the integration time set on the\n"
            "Exposure panel.")
        self.btn_spec_smp.setToolTip(
            "A spectrum of the sample, at the same integration time as the\n"
            "reference - the absorbance only cancels if the two match.")
        self.btn_spec_dark.setToolTip(
            "A dark frame, with the lamp blocked or shuttered. Taken at the\n"
            "current integration time, because a dark is pedestal plus dark\n"
            "current x time.")
        self.btn_spec_ref.clicked.connect(lambda: self.on_grab("reference"))
        self.btn_spec_smp.clicked.connect(lambda: self.on_grab("sample"))
        self.btn_spec_dark.clicked.connect(lambda: self.on_grab("dark"))
        for b in (self.btn_spec_ref, self.btn_spec_smp, self.btn_spec_dark):
            row.addWidget(b)
        gl.addLayout(row)
        gl.addWidget(self.spectra_canvas, stretch=1)

        self._spectra_split = QtWidgets.QSplitter(Qt.Vertical)
        self._band_tables = self._build_band_tables(panel)
        self._spectra_split.addWidget(grp)
        self._spectra_split.addWidget(self._band_tables)
        # The plots are the point; the tables get a readable slice and can be
        # dragged open when a number matters.
        self._spectra_split.setStretchFactor(0, 3)
        self._spectra_split.setStretchFactor(1, 1)
        self._spectra_split.setCollapsible(0, False)
        vbox.addWidget(self._spectra_split, stretch=1)

        self.chk_band_tables = QtWidgets.QCheckBox("Show band value tables")
        self.chk_band_tables.setToolTip(
            "The per-band numbers under the plots. Hide them to give the\n"
            "spectra the whole panel; the tables keep updating either way.")
        self.chk_band_tables.setChecked(
            self._settings.value("view/band_tables", True, type=bool))
        self._band_tables.setVisible(self.chk_band_tables.isChecked())
        self.chk_band_tables.toggled.connect(self._on_band_tables_toggled)
        vbox.addWidget(self.chk_band_tables)

        self._update_band_table()
        return panel

    def _build_band_tables(self, parent=None):
        """Raw counts and the worked numbers, side by side under the plots.

        Split the way the dual-beam GUI splits them: what came off the
        detector on the left, what was made of it on the right.
        """
        widget = QtWidgets.QWidget(parent)
        row = QtWidgets.QHBoxLayout(widget)
        row.setContentsMargins(0, 0, 0, 0)

        def make_table(headers):
            table = QtWidgets.QTableWidget(3, len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.verticalHeader().setVisible(False)
            table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
            table.horizontalHeader().setSectionResizeMode(
                QtWidgets.QHeaderView.Stretch)
            table.setFont(mono_font(8))
            table.setMinimumHeight(110)
            return table

        g1 = QtWidgets.QGroupBox("Raw counts (band values)")
        l1 = QtWidgets.QVBoxLayout(g1)
        self.tbl_raw = make_table(["nm", "Dark", "Reference", "Sample"])
        l1.addWidget(self.tbl_raw)
        row.addWidget(g1)

        g2 = QtWidgets.QGroupBox("Measurement (band values)")
        l2 = QtWidgets.QVBoxLayout(g2)
        self.tbl_meas = make_table(["nm", "Abs", "Abs - baseline", "%T"])
        l2.addWidget(self.tbl_meas)
        self.lbl_ratio = QtWidgets.QLabel("Ratio band 1 / band 2: --")
        self.lbl_ratio.setFont(mono_font(8))
        self.lbl_ratio.setStyleSheet("color: grey;")
        l2.addWidget(self.lbl_ratio)
        row.addWidget(g2)
        return widget

    @Slot(bool)
    def _on_band_tables_toggled(self, shown):
        self._band_tables.setVisible(shown)
        self._settings.setValue("view/band_tables", shown)

    def _on_spec_xrange(self):
        """Apply the Spectra panel's x range, or hand it back to autoscale.

        A reversed or zero-width pair is ignored rather than corrected:
        silently swapping the boxes while someone is still typing the second
        number makes the plot jump about under them."""
        auto = self.chk_spec_xauto.isChecked()
        for w in (self.sp_spec_xlo, self.sp_spec_xhi):
            w.setEnabled(not auto)
        if auto:
            self.spectra_canvas.set_x_range(None)
        else:
            lo, hi = self.sp_spec_xlo.value(), self.sp_spec_xhi.value()
            if hi - lo < 5.0:
                return
            self.spectra_canvas.set_x_range((lo, hi))
        self._settings.setValue("view/spec_xauto", auto)
        self._settings.setValue("view/spec_xlo", self.sp_spec_xlo.value())
        self._settings.setValue("view/spec_xhi", self.sp_spec_xhi.value())

    def _restore_spec_xrange(self):
        """Put back last session's range, with signals blocked so restoring
        does not count as three separate edits."""
        for w, key, default in ((self.sp_spec_xlo, "view/spec_xlo", 380.0),
                                (self.sp_spec_xhi, "view/spec_xhi", 760.0)):
            w.blockSignals(True)
            w.setValue(float(self._settings.value(key, default, type=float)))
            w.blockSignals(False)
        self.chk_spec_xauto.blockSignals(True)
        self.chk_spec_xauto.setChecked(
            self._settings.value("view/spec_xauto", True, type=bool))
        self.chk_spec_xauto.blockSignals(False)
        self._on_spec_xrange()

    # -- status log and menu ----------------------------------------------
    def _build_status_strip(self):
        frame = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(frame)
        layout.setContentsMargins(4, 4, 4, 4)
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(mono_font(8))
        self.log_view.setMinimumHeight(110)
        layout.addWidget(self.log_view)
        return frame

    def log(self, message):
        self.log_view.appendPlainText("[{}] {}".format(
            datetime.now().strftime("%H:%M:%S"), message))

    def _build_menus(self):
        file_menu = self.menuBar().addMenu("&File")
        act_exit = QtGui.QAction("E&xit", self)
        act_exit.setShortcut(QtGui.QKeySequence("Ctrl+Q"))
        act_exit.setStatusTip("Close the spectrometer and quit")
        act_exit.triggered.connect(self.close)
        file_menu.addAction(act_exit)

        view_menu = self.menuBar().addMenu("&View")
        for dock in (self._exposure_dock, self._files_dock,
                     self._plot_dock, self._status_dock):
            view_menu.addAction(dock.toggleViewAction())

        help_menu = self.menuBar().addMenu("&Help")
        act_help = QtGui.QAction("&Help", self)
        act_help.setShortcut(QtGui.QKeySequence(Qt.Key_F1))
        act_help.triggered.connect(self.show_help)
        help_menu.addAction(act_help)
        help_menu.addSeparator()
        act_about = QtGui.QAction("&About", self)
        act_about.triggered.connect(self.show_about)
        help_menu.addAction(act_about)

    @Slot()
    def show_help(self):
        HelpDialog(self).exec()

    @Slot()
    def show_about(self):
        if self._spec is None:
            device = "not connected"
        else:
            info = self._spec.info()
            device = "{} ({}), {} px".format(
                info["model"], info["serial_number"], info["pixels"])
        AboutDialog(self, device=device,
                    backend=usb4000.active_backend()).exec()

    # ------------------------------------------------------- device handling
    @Slot()
    def scan_devices(self):
        self.cmb_device.clear()
        self._devices = []
        if self.chk_simulate.isChecked():
            self.cmb_device.addItem("simulated USB4000")
            self.log("Simulated device selected")
            return
        try:
            usb4000.use_backend(self.cmb_backend.currentText())
        except BackendLockedError as exc:
            active = usb4000.active_backend()
            if active:
                self.cmb_backend.blockSignals(True)
                self.cmb_backend.setCurrentText(active)
                self.cmb_backend.blockSignals(False)
            QtWidgets.QMessageBox.information(
                self, "Restart to change backend", str(exc))
            self.log(str(exc))
        except SpectrometerError as exc:
            self.log("Backend not available: {}".format(exc))

        try:
            self._devices = usb4000.list_spectrometers()
        except SpectrometerError as exc:
            self.cmb_device.addItem("none found")
            self.log(str(exc))
            return
        if not self._devices:
            self.cmb_device.addItem("none found")
            self.log("No spectrometer found - press Diagnostics for why")
            return
        for device in self._devices:
            self.cmb_device.addItem("{} ({})".format(
                getattr(device, "model", "?"),
                getattr(device, "serial_number", "?")))
        loaded = usb4000.active_backend()
        if loaded:
            self.cmb_backend.blockSignals(True)
            self.cmb_backend.setCurrentText(loaded)
            self.cmb_backend.blockSignals(False)
        self.log("{} spectrometer(s) found{}".format(
            len(self._devices), " via {}".format(loaded) if loaded else ""))

    @Slot()
    def show_diagnostics(self):
        try:
            report = usb4000.diagnostics()
        except Exception as exc:                              # pragma: no cover
            report = "could not produce a report: {}".format(exc)
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("Spectrometer diagnostics")
        box.setText("What this Python environment can see:")
        box.setDetailedText(report)
        box.setFont(mono_font())
        box.exec()

    @Slot()
    def toggle_connection(self):
        if self._spec is None:
            self.connect_device()
        else:
            self.disconnect_device()

    def connect_device(self):
        try:
            if self.chk_simulate.isChecked():
                spec = SimulatedUSB4000()
            else:
                if not self._devices:
                    raise SpectrometerError(
                        "No spectrometer to connect to - press Rescan, or "
                        "tick Simulated to work without hardware.")
                spec = USB4000(self._devices[max(0, self.cmb_device.currentIndex())])
            spec.open()
        except SpectrometerError as exc:
            QtWidgets.QMessageBox.warning(self, "Could not connect", str(exc))
            self.log(str(exc))
            return

        self._spec = spec
        self._wavelengths = np.asarray(spec.wavelengths, dtype=float)
        info = spec.info()

        lo_ms = max(0.01, info["integration_min_us"] / 1000.0)
        hi_ms = min(60000.0, info["integration_max_us"] / 1000.0)
        self.sp_exposure.setRange(lo_ms, hi_ms)
        self.sp_exposure.setValue(min(max(10.0, lo_ms), hi_ms))

        self.lbl_device.setText("{}  {}  {} px  {:.0f}-{:.0f} nm".format(
            info["model"], info["serial_number"], info["pixels"],
            info["wavelength_min_nm"], info["wavelength_max_nm"]))
        self.log("Connected to {} ({})".format(
            info["model"], info["serial_number"]))

        self.grp_sim.setVisible(isinstance(spec, SimulatedUSB4000))
        self.on_sim_state_changed()

        self._start_worker()
        self._set_connected(True)
        self.push_settings()

    def disconnect_device(self):
        self.stop_preview_if_running()
        finished = self._stop_worker()
        if finished and self._spec is not None:
            self._spec.close()
        self._spec = None
        self.lbl_device.setText("not connected")
        self._set_connected(False)
        self.log("Disconnected")

    def _set_connected(self, connected):
        for widget in (self.btn_set_exposure, self.btn_auto_exposure,
                       self.btn_live, self.sp_exposure, self.sp_avg,
                       self.sp_boxcar, self.chk_correct_dark,
                       self.chk_correct_nl, self.btn_spec_ref,
                       self.btn_spec_smp, self.btn_spec_dark):
            widget.setEnabled(connected)
        self.btn_connect.setText("Disconnect" if connected else "Connect")
        for widget in (self.cmb_backend, self.chk_simulate, self.cmb_device,
                       self.btn_scan):
            widget.setEnabled(not connected)

    # --------------------------------------------------------------- worker
    def _start_worker(self):
        self._thread = QThread(self)
        self._worker = AcquisitionWorker(self._spec)
        self._worker.moveToThread(self._thread)

        self._worker.grabbed.connect(self.on_grabbed)
        self._worker.preview.connect(self.on_preview)
        self._worker.exposure_result.connect(self.on_exposure_result)
        self._worker.message.connect(self.log)
        self._worker.error.connect(self.on_worker_error)
        self._worker.busy.connect(self.on_busy)

        self.requestSettings.connect(self._worker.apply_settings)
        self.requestGrab.connect(self._worker.grab)
        self.requestPreviewStart.connect(self._worker.start_preview)
        self.requestPreviewStop.connect(self._worker.stop_preview)
        self.requestAutoExposure.connect(self._worker.auto_expose)

        self._thread.start()

    def _stop_worker(self):
        """Shut the acquisition thread down. Returns False if it is still
        busy - a read in progress blocks for up to (integration time x
        frames), and the device must not be closed under it."""
        if self._thread is None:
            return True
        self.requestPreviewStop.emit()
        self._thread.quit()
        timeout_ms = int(2000 + self.sp_exposure.value() * self.sp_avg.value() * 1.5)
        if not self._thread.wait(min(timeout_ms, 60000)):
            self.log("Spectrometer still finishing a read - leaving it open")
            return False
        self._worker = None
        self._thread = None
        return True

    @Slot()
    def push_settings(self):
        if self._worker is None:
            return
        self.requestSettings.emit({
            "integration_ms": self.sp_exposure.value(),
            "scans": self.sp_avg.value(),
            "boxcar": self.sp_boxcar.value(),
            "correct_dark": self.chk_correct_dark.isChecked(),
            "correct_nonlinearity": self.chk_correct_nl.isChecked(),
        })
        self.lbl_exposure.setText("Integration time: {:.2f} ms x {} frames".format(
            self.sp_exposure.value(), self.sp_avg.value()))
        if self.sp_exposure.value() > LONG_EXPOSURE_WARN_MS:
            self.log(
                "NOTE: {:.0f} ms is a long integration time - the USB read can "
                "time out before the spectrum comes back, and dark current "
                "grows with it.".format(self.sp_exposure.value()))

    @Slot(bool)
    def on_busy(self, busy):
        for b in (self.btn_spec_ref, self.btn_spec_smp, self.btn_spec_dark,
                  self.btn_auto_exposure):
            b.setEnabled(not busy)
        if busy:
            # Indeterminate: a grab has no progress to report, but a stalled
            # window and a working one should not look the same.
            self.progress.setRange(0, 0)
            self.statusBar().showMessage("working...")
        else:
            self.progress.setRange(0, 1)
            self.progress.setValue(0)
            self.statusBar().clearMessage()

    @Slot(str)
    def on_worker_error(self, message):
        self.log(message)
        lowered = message.lower()
        lost = any(w in lowered for w in (
            "timed out", "timeout", "no such device", "disconnect",
            "not open", "pipe error", "input/output error", "access denied"))
        if lost and self._spec is not None:
            # A read that times out leaves the device claimed but unusable.
            # Holding that handle open stops this program AND every other one
            # from finding the spectrometer again, which looks exactly like
            # the instrument having vanished. Let it go instead.
            self.log("Releasing the spectrometer after that failure.")
            self.disconnect_device()
            message += (
                "\n\nThe spectrometer has been released. Unplug it, wait a "
                "few seconds, plug it back in, then press Rescan and Connect.")
        QtWidgets.QMessageBox.warning(self, "Spectrometer error", message)

    # ---------------------------------------------------------------- grabs
    def on_grab(self, kind):
        if self._spec is None:
            return
        self.log("Reading {} spectrum...".format(kind))
        self.requestGrab.emit(kind)

    @Slot(str, object)
    def on_grabbed(self, kind, counts):
        counts = np.asarray(counts, dtype=float)
        # kind is 'dark', 'reference' or 'sample', matching the attributes.
        setattr(self, "_" + kind, counts)
        self.spectra_canvas.set_trace(kind, self._wavelengths, counts)
        peak = float(np.nanmax(counts))
        saturation = float(getattr(self._spec, "saturation_counts", 65535.0))
        self.log("{} spectrum stored - peak {:.0f} counts ({:.0f} % of full "
                 "scale)".format(kind.capitalize(), peak,
                                 100.0 * peak / saturation))
        if peak >= 0.92 * saturation:
            self.log("WARNING: {} spectrum is near saturation - reduce the "
                     "integration time and retake every spectrum".format(kind))
        self._recompute()
        if kind == "dark" and self._dark_after_exposure:
            self._dark_after_exposure = False
            QtWidgets.QMessageBox.information(
                self, "Dark stored",
                "Dark stored at this integration time.\n\n"
                "Restore the light, put the blank in the beam and press "
                "Grab reference.")

    def _recompute(self):
        if self._reference is None or self._sample is None:
            self._absorbance = None
            self.spectra_canvas.set_absorbance(self._wavelengths, None)
        else:
            self._absorbance = absorbance(
                self._dark, self._reference, self._sample,
                min_reference_fraction=self.sp_min_signal.value() / 100.0)
            self.spectra_canvas.set_absorbance(self._wavelengths,
                                               self._absorbance)
        self.spectra_canvas.rescale()
        self._update_band_table()
        self._update_stored_label()

    # -------------------------------------------------------------- preview
    @Slot()
    def toggle_preview(self):
        if self._previewing:
            self.stop_preview_if_running()
        else:
            self._previewing = True
            self.btn_live.setText("Stop live preview")
            self.requestPreviewStart.emit()
            self.log("Live preview started")

    def stop_preview_if_running(self):
        if self._previewing:
            self._previewing = False
            self.btn_live.setText("Start live preview")
            self.requestPreviewStop.emit()
            self.spectra_canvas.set_trace("live", None, None)
            self.spectra_canvas.draw_idle()
            self.log("Live preview stopped")

    @Slot(object)
    def on_preview(self, counts):
        if not self._previewing:
            # The stop is queued across threads, so a frame already in flight
            # arrives after it. Drawing that one leaves a live trace on the
            # plot that nothing will ever clear.
            return
        counts = np.asarray(counts, dtype=float)
        self._last_live = counts
        self.spectra_canvas.set_trace("live", self._wavelengths, counts)
        self.spectra_canvas.rescale()
        peak_index = int(np.nanargmax(counts))
        saturation = float(getattr(self._spec, "saturation_counts", 65535.0))
        self.lbl_live.setText("Peak: {:7.0f} counts at {:7.1f} nm ({:.0f} %)".format(
            counts[peak_index], self._wavelengths[peak_index],
            100.0 * counts[peak_index] / saturation))

    # -------------------------------------------------------- auto exposure
    @Slot()
    def on_auto_exposure(self):
        if self._spec is None:
            return
        if not self._confirm_lamp_for_exposure():
            self.log("Auto exposure cancelled.")
            return
        self.push_settings()
        self.log("Auto exposure: aiming for {:.0f} % of full scale".format(
            100 * AUTO_EXPOSURE_TARGET))
        self.requestAutoExposure.emit(AUTO_EXPOSURE_TARGET)

    def _confirm_lamp_for_exposure(self):
        """
        Say what the instrument has to be doing before the walk starts.

        Auto exposure sets the integration time from the light, so the lamp
        has to be ON for it - with the lamp off it can only report that
        there is nothing to see. The dark belongs afterwards, taken at
        whatever exposure this settles on: a dark taken first is thrown away
        the moment the integration time changes.
        """
        if self._settings.value("prompts/skip_lamp_check", False, type=bool):
            return True
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("Before setting the integration time")
        box.setIcon(QtWidgets.QMessageBox.Information)
        box.setText(
            "Auto exposure sets the integration time from the light, so it "
            "needs:\n\n"
            "    \u2022  the lamp ON and warmed up\n"
            "    \u2022  the blank in the beam\n\n"
            "The dark comes next, not now. As soon as the integration time "
            "settles you will be asked to block the lamp and take it - a dark "
            "only belongs to the exposure it was taken at, so one taken "
            "beforehand would be thrown away by this step.")
        box.setStandardButtons(
            QtWidgets.QMessageBox.Ok | QtWidgets.QMessageBox.Cancel)
        box.setDefaultButton(QtWidgets.QMessageBox.Ok)
        skip = QtWidgets.QCheckBox("Don't show this again")
        box.setCheckBox(skip)
        answer = box.exec()
        if skip.isChecked():
            self._settings.setValue("prompts/skip_lamp_check", True)
        return answer == QtWidgets.QMessageBox.Ok

    @Slot(float, float, bool)
    def on_exposure_result(self, ms, fraction, ok):
        self.sp_exposure.blockSignals(True)
        self.sp_exposure.setValue(ms)
        self.sp_exposure.blockSignals(False)
        self.lbl_exposure.setText(
            "Integration time: {:.2f} ms x {} frames".format(
                ms, self.sp_avg.value()))
        if ok:
            self.log("Auto exposure settled at {:.2f} ms ({:.0f} % of full "
                     "scale)".format(ms, 100.0 * fraction))
        else:
            # The worker has already said which way it failed and what to
            # check, so do not guess at it a second time.
            self.log("Auto exposure stopped at {:.2f} ms ({:.0f} % of full "
                     "scale) without reaching the target.".format(
                         ms, 100.0 * fraction))
        if self._dark is not None or self._reference is not None:
            self.log("NOTE: the integration time moved - the stored dark and "
                     "reference were taken at the old one and should be "
                     "retaken")
        if ok:
            self._offer_dark_after_exposure(ms)

    def _offer_dark_after_exposure(self, ms):
        """
        Offer to take the dark as soon as the exposure settles.

        A dark is pedestal plus dark current times integration time, so it
        belongs to one exposure and one only. Settling the integration time
        is therefore the moment to take it, and it is also the moment any
        earlier dark stops being valid.
        """
        if self._spec is None:
            return
        stale = (" The dark you already have was taken at a different "
                 "exposure and no longer applies." if self._dark is not None
                 else "")
        answer = QtWidgets.QMessageBox.question(
            self, "Take the dark now?",
            "Integration time is set to {:.2f} ms.\n\n"
            "A dark spectrum belongs to one integration time, so this is the "
            "moment to take it.{}\n\n"
            "Block the lamp or close the shutter, then press Yes.".format(
                ms, stale),
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.Yes)
        if answer != QtWidgets.QMessageBox.Yes:
            self.log("Dark not taken - it must be taken at {:.2f} ms to match "
                     "the reference and the sample.".format(ms))
            return
        self._dark_after_exposure = True
        self.on_grab("dark")

    # ---------------------------------------------------------------- bands
    @Slot()
    def on_bands_changed(self):
        self.spectra_canvas.set_band_wavelengths(
            self.sp_band1.value(), self.sp_band2.value(),
            self.sp_baseline.value())
        # The signal threshold decides which pixels have an absorbance at
        # all, so moving it has to go back through the calculation.
        self._recompute()

    def band_values(self):
        """(band1, band2, baseline, corrected1, corrected2, ratio) absorbances."""
        if self._absorbance is None:
            return (float("nan"),) * 6
        hw = self.sp_halfwidth.value()
        a1 = band_value(self._wavelengths, self._absorbance,
                        self.sp_band1.value(), hw)
        a2 = band_value(self._wavelengths, self._absorbance,
                        self.sp_band2.value(), hw)
        ab = band_value(self._wavelengths, self._absorbance,
                        self.sp_baseline.value(), hw)
        c1, c2 = a1 - ab, a2 - ab
        ratio = c1 / c2 if np.isfinite(c2) and abs(c2) > 1e-12 else float("nan")
        return a1, a2, ab, c1, c2, ratio

    def _update_band_table(self):
        """Fill the two tables under the plots from the stored spectra."""
        if not hasattr(self, "tbl_raw"):
            return                       # called before the panel exists
        a1, a2, ab, c1, c2, ratio = self.band_values()
        hw = self.sp_halfwidth.value()
        centres = (self.sp_band1.value(), self.sp_band2.value(),
                   self.sp_baseline.value())
        names = ("Band 1", "Band 2", "Baseline")

        def cell(value, fmt="{:.4f}"):
            item = QtWidgets.QTableWidgetItem(
                "--" if value is None or not np.isfinite(value)
                else fmt.format(value))
            item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
            return item

        def counts_at(spectrum, centre):
            if spectrum is None or self._wavelengths is None:
                return None
            return band_value(self._wavelengths, spectrum, centre, hw)

        for r, (name, centre) in enumerate(zip(names, centres)):
            label = QtWidgets.QTableWidgetItem("{} {:.1f}".format(name, centre))
            self.tbl_raw.setItem(r, 0, label)
            for col, spectrum in enumerate((self._dark, self._reference,
                                            self._sample), start=1):
                self.tbl_raw.setItem(
                    r, col, cell(counts_at(spectrum, centre), "{:.0f}"))

        absorbances = (a1, a2, ab)
        corrected = (c1, c2, None)
        for r, (name, centre) in enumerate(zip(names, centres)):
            self.tbl_meas.setItem(
                r, 0, QtWidgets.QTableWidgetItem(
                    "{} {:.1f}".format(name, centre)))
            self.tbl_meas.setItem(r, 1, cell(absorbances[r]))
            self.tbl_meas.setItem(r, 2, cell(corrected[r]))
            # Transmittance is just the absorbance read the other way round,
            # but it is the number people check a blank against.
            transmittance = (100.0 * 10.0 ** (-absorbances[r])
                             if absorbances[r] is not None
                             and np.isfinite(absorbances[r]) else None)
            self.tbl_meas.setItem(r, 3, cell(transmittance, "{:.2f}"))

        self.lbl_ratio.setText(
            "Ratio band 1 / band 2: {}".format(
                "--" if not np.isfinite(ratio) else "{:.4f}".format(ratio)))

    def _update_stored_label(self):
        def describe(name, data):
            if data is None:
                return "{:<10} none".format(name + ":")
            return "{:<10} peak {:.0f} counts".format(
                name + ":", float(np.nanmax(data)))

        self.lbl_stored.setText("\n".join((
            describe("dark", self._dark),
            describe("reference", self._reference),
            describe("sample", self._sample),
            describe("absorbance", None) if self._absorbance is None
            else "absorbance: computed",
        )))

    @Slot()
    def clear_stored(self):
        self._dark = self._reference = self._sample = None
        for kind in ("dark", "reference", "sample"):
            self.spectra_canvas.set_trace(kind, None, None)
        self._recompute()
        self.log("Cleared the stored dark, reference and sample")

    # ----------------------------------------------------------------- save
    @Slot()
    def choose_folder(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Folder for saved spectra", self.ed_folder.text())
        if folder:
            self.ed_folder.setText(folder)
            self._settings.setValue("files/folder", folder)

    @Slot()
    def save_measurement(self):
        if self._reference is None or self._sample is None:
            QtWidgets.QMessageBox.information(
                self, "Nothing to save",
                "A reference and a sample spectrum are needed before there "
                "is an absorbance to save.")
            return
        folder = self.ed_folder.text().strip()
        if not os.path.isdir(folder):
            QtWidgets.QMessageBox.warning(
                self, "No such folder", "{} does not exist.".format(folder))
            return

        name = self.ed_sample_name.text().strip() or "spectrum"
        safe = "".join(c for c in name if c.isalnum() or c in " _-").strip() or "spectrum"
        path = os.path.join(folder, "{}_{}.csv".format(
            safe, datetime.now().strftime("%Y%m%d_%H%M%S")))

        a1, a2, ab, c1, c2, ratio = self.band_values()
        info = self._spec.info() if self._spec is not None else {}
        meta = [
            ("written_by", "USB4000_abs_gui.py v{}".format(GUI_VERSION)),
            ("saved", datetime.now().astimezone().isoformat(timespec="seconds")),
            ("sample_name", name),
            ("notes", self.ed_notes.text().strip()),
            ("model", info.get("model", "")),
            ("serial_number", info.get("serial_number", "")),
            ("integration_time_ms", "{:.3f}".format(self.sp_exposure.value())),
            ("frames_averaged", self.sp_avg.value()),
            ("boxcar_half_width", self.sp_boxcar.value()),
            ("electric_dark_correction", self.chk_correct_dark.isChecked()),
            ("nonlinearity_correction", self.chk_correct_nl.isChecked()),
            ("dark_spectrum", self._dark is not None),
            ("band1_nm", self.sp_band1.value()),
            ("band2_nm", self.sp_band2.value()),
            ("baseline_nm", self.sp_baseline.value()),
            ("band_half_width_nm", self.sp_halfwidth.value()),
            ("A_band1", "{:.6f}".format(a1)),
            ("A_band2", "{:.6f}".format(a2)),
            ("A_baseline", "{:.6f}".format(ab)),
            ("A_band1_corrected", "{:.6f}".format(c1)),
            ("A_band2_corrected", "{:.6f}".format(c2)),
            ("ratio_band1_band2", "{:.6f}".format(ratio)),
        ]

        dark = (np.full_like(self._wavelengths, np.nan) if self._dark is None
                else self._dark)
        columns = [
            ("wavelength_nm", self._wavelengths),
            ("dark_counts", dark),
            ("reference_counts", self._reference),
            ("sample_counts", self._sample),
            ("absorbance", self._absorbance),
        ]
        try:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                fh.write("# USB4000 single-beam absorbance measurement\n")
                for key, value in meta:
                    fh.write("# {} = {}\n".format(key, value))
                fh.write(",".join(name for name, _ in columns) + "\n")
                data = np.column_stack([values for _, values in columns])
                for row in data:
                    fh.write(",".join(
                        "" if not np.isfinite(v) else "{:.6g}".format(v)
                        for v in row) + "\n")
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "Could not save", str(exc))
            return

        self._settings.setValue("files/folder", folder)
        self.lbl_saved.setText("saved {}".format(os.path.basename(path)))
        self.log("Saved {}".format(path))

    # -------------------------------------------------------------- closing
    def closeEvent(self, event):
        try:
            self.stop_preview_if_running()
            if self._stop_worker() and self._spec is not None:
                self._spec.close()
            self._spec = None
        finally:
            super().closeEvent(event)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=APP_NAME)
    parser.add_argument("--simulate", action="store_true",
                        help="start with the simulated spectrometer selected")
    parser.add_argument("--backend", default="auto",
                        choices=["auto", "cseabreeze", "pyseabreeze"],
                        help="seabreeze backend to use")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if sys.platform == "win32":
        # Without an explicit AppUserModelID, Windows groups the window under
        # python.exe and shows python's icon on the taskbar instead of ours.
        try:
            import ctypes

            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "ANU.Ellwood.USB4000.Absorbance")
        except Exception:
            pass

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    icon = icon_path()
    if icon:
        app.setWindowIcon(QtGui.QIcon(icon))
    window = MainWindow(simulate=args.simulate, backend=args.backend)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
