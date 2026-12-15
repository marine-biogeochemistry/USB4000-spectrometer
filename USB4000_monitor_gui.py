"""
USB4000_monitor_gui.py
======================

PySide6 front end for the Ocean Optics USB4000 spectrometer.

  * streams spectra live from the device and plots them
  * integration time, scans to average, boxcar smoothing, dark / nonlinearity
    corrections
  * stores a dark and a reference spectrum, and displays raw counts,
    dark-corrected counts, transmittance or absorbance
  * saves a single spectrum to disk (snapshot), or logs a continuous
    time series to CSV with optional wavelength trimming and file rollover

Driver side lives in usb4000.py, the same comms-module + GUI split used for
the QSL-2101 PAR meter and the pH/O2 instrument.

Run with:
    python USB4000_monitor_gui.py
    python USB4000_monitor_gui.py --simulate          # no hardware needed
    python USB4000_monitor_gui.py --backend pyseabreeze

Requires: PySide6, numpy, seabreeze, and either pyqtgraph (preferred, much
faster) or matplotlib for the plot.

Author: Michael Ellwood
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone

import numpy as np

from PySide6.QtCore import Qt, QObject, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

import usb4000
from usb4000 import (
    SATURATION_WARN_FRACTION,
    BackendLockedError,
    SpectrometerError,
    SimulatedUSB4000,
    USB4000,
    boxcar,
    spectrum_in_mode,
)

APP_NAME = "USB4000 spectrometer monitor"

DISPLAY_MODES = [
    ("Raw counts", "raw"),
    ("Dark corrected", "dark"),
    ("Transmittance (%)", "transmittance"),
    ("Absorbance", "absorbance"),
]

# ---------------------------------------------------------------------------
# Plot widget - pyqtgraph if it is installed, matplotlib otherwise
# ---------------------------------------------------------------------------

try:
    import pyqtgraph as pg

    _HAVE_PYQTGRAPH = True
except Exception:                                             # pragma: no cover
    pg = None
    _HAVE_PYQTGRAPH = False


class SpectrumPlot(QWidget):
    """Wavelength vs signal, with an optional overlay trace."""

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self._backend = "pyqtgraph" if _HAVE_PYQTGRAPH else "matplotlib"

        if _HAVE_PYQTGRAPH:
            pg.setConfigOptions(antialias=False, background="w", foreground="k")
            self._plot = pg.PlotWidget()
            self._plot.showGrid(x=True, y=True, alpha=0.25)
            self._plot.setLabel("bottom", "Wavelength (nm)")
            self._plot.setLabel("left", "counts")
            self._plot.addLegend(offset=(-10, 10))
            self._curve = self._plot.plot(
                pen=pg.mkPen((0, 90, 180), width=1), name="live"
            )
            self._overlay = self._plot.plot(
                pen=pg.mkPen((200, 70, 60), width=1, style=Qt.DashLine), name="overlay"
            )
            self._overlay.setVisible(False)
            layout.addWidget(self._plot)
        else:
            try:
                from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
                from matplotlib.figure import Figure
            except Exception as exc:                          # pragma: no cover
                raise RuntimeError(
                    "Neither pyqtgraph nor matplotlib is available - install one "
                    "of them ('pip install pyqtgraph' recommended)."
                ) from exc
            self._figure = Figure(figsize=(6, 4), tight_layout=True)
            self._canvas = FigureCanvasQTAgg(self._figure)
            self._ax = self._figure.add_subplot(111)
            self._ax.set_xlabel("Wavelength (nm)")
            self._ax.set_ylabel("counts")
            self._ax.grid(True, alpha=0.25)
            (self._line,) = self._ax.plot([], [], lw=0.8, color="#005ab4", label="live")
            (self._overlay_line,) = self._ax.plot(
                [], [], lw=0.8, ls="--", color="#c8463c", label="overlay"
            )
            self._overlay_line.set_visible(False)
            self._auto_y = True
            self._auto_x = True
            layout.addWidget(self._canvas)

        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)

    # -- labels ------------------------------------------------------------
    def set_y_label(self, text):
        if _HAVE_PYQTGRAPH:
            self._plot.setLabel("left", text)
        else:
            self._ax.set_ylabel(text)

    # -- data --------------------------------------------------------------
    def update_curve(self, x, y):
        if _HAVE_PYQTGRAPH:
            self._curve.setData(x, y)
        else:
            self._line.set_data(x, y)
            if self._auto_x or self._auto_y:
                self._ax.relim()
                self._ax.autoscale_view(scalex=self._auto_x, scaley=self._auto_y)
            self._canvas.draw_idle()

    def set_overlay(self, x, y, label="overlay"):
        if _HAVE_PYQTGRAPH:
            self._overlay.setData(x, y)
            self._overlay.setVisible(True)
        else:
            self._overlay_line.set_data(x, y)
            self._overlay_line.set_label(label)
            self._overlay_line.set_visible(True)
            self._canvas.draw_idle()

    def clear_overlay(self):
        if _HAVE_PYQTGRAPH:
            self._overlay.setVisible(False)
            self._overlay.setData([], [])
        else:
            self._overlay_line.set_visible(False)
            self._overlay_line.set_data([], [])
            self._canvas.draw_idle()

    # -- ranges ------------------------------------------------------------
    def set_x_range(self, lo, hi):
        if _HAVE_PYQTGRAPH:
            self._plot.enableAutoRange(axis="x", enable=False)
            self._plot.setXRange(float(lo), float(hi), padding=0.0)
        else:
            self._auto_x = False
            self._ax.set_xlim(float(lo), float(hi))
            self._canvas.draw_idle()

    def auto_x(self):
        if _HAVE_PYQTGRAPH:
            self._plot.enableAutoRange(axis="x", enable=True)
        else:
            self._auto_x = True
            self._canvas.draw_idle()

    def set_y_range(self, lo, hi):
        if _HAVE_PYQTGRAPH:
            self._plot.enableAutoRange(axis="y", enable=False)
            self._plot.setYRange(float(lo), float(hi), padding=0.0)
        else:
            self._auto_y = False
            self._ax.set_ylim(float(lo), float(hi))
            self._canvas.draw_idle()

    def auto_y(self):
        if _HAVE_PYQTGRAPH:
            self._plot.enableAutoRange(axis="y", enable=True)
        else:
            self._auto_y = True
            self._canvas.draw_idle()


# ---------------------------------------------------------------------------
# CSV logging
# ---------------------------------------------------------------------------

def _iso_now():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _timestamp_for_filename():
    return datetime.now().strftime("%Y%m%d_%H%M%S")


class SpectrumLogger:
    """
    One CSV file of a spectrum time series.

    Layout (readable straight into pandas with ``comment='#'``)::

        # ... metadata ...
        timestamp_iso,elapsed_s,integration_ms,scans_averaged,200.000,200.247,...
        2026-12-04T07:20:01.123+11:00,0.000,100.0,1,1183,1190,...
    """

    LEAD_COLUMNS = ["timestamp_iso", "elapsed_s", "integration_ms", "scans_averaged"]

    def __init__(self, path, wavelengths, meta=None, value_label="counts"):
        self.path = path
        self.wavelengths = np.asarray(wavelengths, dtype=float)
        self.rows = 0
        self.started = time.time()
        self._fh = open(path, "w", newline="", encoding="utf-8")
        meta = dict(meta or {})
        meta.setdefault("written_by", "USB4000_monitor_gui.py")
        meta.setdefault("started_iso", _iso_now())
        meta.setdefault("value", value_label)
        meta.setdefault("pixels_saved", int(self.wavelengths.size))
        self._fh.write("# USB4000 spectrum time series\n")
        for key, value in meta.items():
            self._fh.write(f"# {key} = {value}\n")
        self._fh.write(
            "# columns = timestamp_iso, elapsed_s, integration_ms, "
            "scans_averaged, then one column per wavelength in nm\n"
        )
        header = self.LEAD_COLUMNS + [f"{w:.3f}" for w in self.wavelengths]
        self._fh.write(",".join(header) + "\n")
        self._fh.flush()

    def write(self, values, integration_ms, scans, timestamp=None):
        if self._fh is None:
            return
        t = time.time() if timestamp is None else timestamp
        elapsed = t - self.started
        cells = [
            _iso_now(),
            f"{elapsed:.3f}",
            f"{integration_ms:.3f}",
            str(int(scans)),
        ]
        cells.extend("" if not np.isfinite(v) else f"{v:.6g}" for v in values)
        self._fh.write(",".join(cells) + "\n")
        self.rows += 1
        if self.rows % 20 == 0:
            self._fh.flush()

    def close(self):
        if self._fh is not None:
            try:
                self._fh.flush()
                self._fh.close()
            finally:
                self._fh = None


def read_snapshot_column(path, column="counts"):
    """
    Pull one column out of a snapshot CSV written by :func:`save_snapshot`.

    Reads the '#' metadata block, then the column header, then the numbers.
    Used by "Load dark..." / "Load reference..." so a dark or reference taken
    in an earlier session can be reused.
    """
    with open(path, "r", encoding="utf-8") as fh:
        header = None
        values = []
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if header is None:
                header = [name.strip() for name in line.split(",")]
                continue
            cells = line.split(",")
            values.append(cells)
    if header is None:
        raise ValueError("no column header found in that file")
    if column not in header:
        raise ValueError(
            f"that file has no '{column}' column (found: {', '.join(header)})"
        )
    index = header.index(column)
    out = np.empty(len(values), dtype=float)
    for i, cells in enumerate(values):
        cell = cells[index].strip() if index < len(cells) else ""
        out[i] = float(cell) if cell else np.nan
    return out


def save_snapshot(path, wavelengths, raw, dark=None, reference=None, meta=None):
    """Write one spectrum (plus whatever references are stored) as a CSV."""
    wavelengths = np.asarray(wavelengths, dtype=float)
    raw = np.asarray(raw, dtype=float)
    columns = [("wavelength_nm", wavelengths), ("counts", raw)]
    if dark is not None:
        columns.append(("dark_counts", np.asarray(dark, dtype=float)))
    if reference is not None:
        columns.append(("reference_counts", np.asarray(reference, dtype=float)))
    if reference is not None:
        t, _, _ = spectrum_in_mode(raw, dark, reference, "transmittance")
        a, _, _ = spectrum_in_mode(raw, dark, reference, "absorbance")
        columns.append(("transmittance_pct", t))
        columns.append(("absorbance", a))

    meta = dict(meta or {})
    meta.setdefault("written_by", "USB4000_monitor_gui.py")
    meta.setdefault("saved_iso", _iso_now())

    with open(path, "w", newline="", encoding="utf-8") as fh:
        fh.write("# USB4000 single spectrum\n")
        for key, value in meta.items():
            fh.write(f"# {key} = {value}\n")
        fh.write(",".join(name for name, _ in columns) + "\n")
        data = np.column_stack([values for _, values in columns])
        for row in data:
            fh.write(",".join("" if not np.isfinite(v) else f"{v:.6g}" for v in row) + "\n")
    return path


# ---------------------------------------------------------------------------
# Acquisition worker - runs in its own thread
# ---------------------------------------------------------------------------

class AcquisitionWorker(QObject):
    """
    Owns the spectrometer while streaming, and writes the log files.

    Each frame is acquired, averaged, smoothed and emitted; the event loop is
    allowed to run between frames so the settings slots below take effect
    immediately.
    """

    frame = Signal(object, float, int)          # counts, timestamp, scans used
    error = Signal(str)
    note = Signal(str)
    started = Signal()
    stopped = Signal()
    log_status = Signal(str, int)               # current file path, rows written
    log_closed = Signal(str, int)               # finished file path, rows written

    def __init__(self, spectrometer, parent=None):
        super().__init__(parent)
        self._spec = spectrometer
        self._running = False

        self._scans = 1
        self._boxcar = 0
        self._correct_dark = False
        self._correct_nl = False
        self._integration_us = spectrometer.integration_time_us

        self._dark = None
        self._reference = None

        self._logger = None
        self._log_cfg = None
        self._log_last = 0.0
        self._log_file_started = 0.0

    # -- streaming ---------------------------------------------------------
    @Slot()
    def start(self):
        if self._running:
            return
        self._running = True
        self.started.emit()
        QTimer.singleShot(0, self._acquire_once)

    @Slot()
    def stop(self):
        self._running = False

    @Slot()
    def shutdown(self):
        self._running = False
        self._close_logger()

    def _acquire_once(self):
        if not self._running:
            self.stopped.emit()
            return
        try:
            total = None
            used = 0
            for _ in range(max(1, self._scans)):
                y = self._spec.read(self._correct_dark, self._correct_nl)
                total = y if total is None else total + y
                used += 1
                if not self._running:
                    break
            counts = total / max(1, used)
            if self._boxcar > 0:
                counts = boxcar(counts, self._boxcar)
        except SpectrometerError as exc:
            self._running = False
            self.error.emit(str(exc))
            self.stopped.emit()
            return
        except Exception as exc:                              # pragma: no cover
            self._running = False
            self.error.emit(f"acquisition failed: {exc}")
            self.stopped.emit()
            return

        for message in getattr(self._spec, "take_notes", lambda: [])():
            self.note.emit(message)

        now = time.time()
        self.frame.emit(counts, now, used)
        self._maybe_log(counts, now, used)

        if self._running:
            QTimer.singleShot(0, self._acquire_once)
        else:
            self.stopped.emit()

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
        if "integration_us" in settings:
            try:
                self._integration_us = self._spec.set_integration_time_us(
                    settings["integration_us"]
                )
            except SpectrometerError as exc:
                self.error.emit(str(exc))

    @Slot(object, object)
    def set_references(self, dark, reference):
        self._dark = None if dark is None else np.asarray(dark, dtype=float)
        self._reference = None if reference is None else np.asarray(reference, dtype=float)

    # -- logging -----------------------------------------------------------
    @Slot(dict)
    def start_logging(self, cfg):
        """
        cfg keys: folder, prefix, interval_s, rollover_min, mode, mask, meta
        """
        self._close_logger()
        self._log_cfg = dict(cfg)
        self._log_last = 0.0
        try:
            self._open_logger()
        except OSError as exc:
            self._log_cfg = None
            self.error.emit(f"could not open log file: {exc}")

    @Slot()
    def stop_logging(self):
        path, rows = "", 0
        if self._logger is not None:
            path, rows = self._logger.path, self._logger.rows
        self._close_logger()
        self._log_cfg = None
        self.log_closed.emit(path, rows)

    def _open_logger(self):
        cfg = self._log_cfg
        mask = cfg.get("mask")
        wl = np.asarray(self._spec.wavelengths, dtype=float)
        if mask is not None:
            wl = wl[mask]
        name = f"{cfg.get('prefix', 'USB4000')}_{_timestamp_for_filename()}.csv"
        path = os.path.join(cfg["folder"], name)
        meta = dict(cfg.get("meta") or {})
        meta["mode"] = cfg.get("mode", "raw")
        self._logger = SpectrumLogger(
            path, wl, meta=meta, value_label=cfg.get("value_label", "counts")
        )
        self._log_file_started = time.time()
        self.log_status.emit(self._logger.path, self._logger.rows)

    def _close_logger(self):
        if self._logger is not None:
            self._logger.close()
            self._logger = None

    def _maybe_log(self, counts, now, scans):
        if self._logger is None or self._log_cfg is None:
            return
        interval = float(self._log_cfg.get("interval_s", 0.0) or 0.0)
        if interval > 0.0 and (now - self._log_last) < interval:
            return
        self._log_last = now

        rollover_min = float(self._log_cfg.get("rollover_min", 0.0) or 0.0)
        if rollover_min > 0.0 and (now - self._log_file_started) >= rollover_min * 60.0:
            try:
                self._close_logger()
                self._open_logger()
            except OSError as exc:
                self.error.emit(f"could not roll over log file: {exc}")
                self._log_cfg = None
                return

        mode = self._log_cfg.get("mode", "raw")
        values, _, _ = spectrum_in_mode(counts, self._dark, self._reference, mode)
        mask = self._log_cfg.get("mask")
        if mask is not None:
            values = np.asarray(values)[mask]
        try:
            self._logger.write(values, self._integration_us / 1000.0, scans, timestamp=now)
        except OSError as exc:
            self.error.emit(f"log write failed: {exc}")
            self._close_logger()
            self._log_cfg = None
            return
        self.log_status.emit(self._logger.path, self._logger.rows)


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class MainWindow(QMainWindow):

    requestStart = Signal()
    requestStop = Signal()
    requestShutdown = Signal()
    requestSettings = Signal(dict)
    requestReferences = Signal(object, object)
    requestStartLogging = Signal(dict)
    requestStopLogging = Signal()

    def __init__(self, simulate=False, backend="auto", parent=None):
        super().__init__(parent)
        self.setWindowTitle(APP_NAME)
        self.resize(1280, 760)

        self._simulate_default = bool(simulate)
        self._backend = backend

        self._spec = None
        self._thread = None
        self._worker = None
        self._streaming = False

        self._wavelengths = None
        self._last_raw = None
        self._dark = None
        self._reference = None
        self._capture = None                 # pending dark/reference capture

        self._frame_count = 0
        self._fps_t0 = time.time()
        self._last_redraw = 0.0
        self._redraw_min_interval = 0.05     # cap the plot at ~20 Hz

        self._devices = []

        self._build_ui()
        self._set_connected(False)
        QTimer.singleShot(100, self.scan_devices)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        splitter = QSplitter(Qt.Horizontal)

        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(8, 8, 8, 8)
        controls_layout.addWidget(self._build_device_group())
        controls_layout.addWidget(self._build_acquisition_group())
        controls_layout.addWidget(self._build_display_group())
        controls_layout.addWidget(self._build_reference_group())
        controls_layout.addWidget(self._build_logging_group())
        controls_layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidget(controls)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(360)
        scroll.setMaximumWidth(460)

        self.plot = SpectrumPlot()

        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.addWidget(self.plot, 1)
        self.readout = QLabel("")
        font = QFont()
        font.setStyleHint(QFont.Monospace)
        font.setFamily("Consolas")
        self.readout.setFont(font)
        self.readout.setContentsMargins(8, 2, 8, 6)
        right_layout.addWidget(self.readout)

        splitter.addWidget(scroll)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        self.setCentralWidget(splitter)

        self.setStatusBar(QStatusBar())
        self.statusBar().showMessage(
            f"plot backend: {self.plot._backend}   |   ready"
        )

    def _build_device_group(self):
        box = QGroupBox("Spectrometer")
        form = QFormLayout(box)

        self.backend_combo = QComboBox()
        self.backend_combo.addItems(["auto", "cseabreeze", "pyseabreeze"])
        if self._backend in ("cseabreeze", "pyseabreeze"):
            self.backend_combo.setCurrentText(self._backend)
        form.addRow("seabreeze backend", self.backend_combo)

        self.simulate_check = QCheckBox("Simulated device (no hardware)")
        self.simulate_check.setChecked(self._simulate_default)
        form.addRow("", self.simulate_check)

        self.device_combo = QComboBox()
        self.device_combo.setMinimumWidth(180)
        form.addRow("Device", self.device_combo)

        buttons = QHBoxLayout()
        self.scan_button = QPushButton("Rescan")
        self.scan_button.clicked.connect(self.scan_devices)
        self.diagnostics_button = QPushButton("Diagnostics")
        self.diagnostics_button.setToolTip(
            "What is installed, which backend is loaded, and what it can see"
        )
        self.diagnostics_button.clicked.connect(self.show_diagnostics)
        self.connect_button = QPushButton("Connect")
        self.connect_button.clicked.connect(self.toggle_connection)
        buttons.addWidget(self.scan_button)
        buttons.addWidget(self.diagnostics_button)
        buttons.addWidget(self.connect_button)
        holder = QWidget()
        holder.setLayout(buttons)
        form.addRow("", holder)

        self.device_info = QLabel("not connected")
        self.device_info.setWordWrap(True)
        form.addRow("", self.device_info)
        return box

    def _build_acquisition_group(self):
        box = QGroupBox("Acquisition")
        form = QFormLayout(box)

        self.integration_spin = QDoubleSpinBox()
        self.integration_spin.setDecimals(3)
        self.integration_spin.setRange(0.01, 60000.0)
        self.integration_spin.setValue(100.0)
        self.integration_spin.setSuffix(" ms")
        self.integration_spin.setKeyboardTracking(False)
        self.integration_spin.valueChanged.connect(self.push_settings)
        form.addRow("Integration time", self.integration_spin)

        self.scans_spin = QSpinBox()
        self.scans_spin.setRange(1, 200)
        self.scans_spin.setValue(1)
        self.scans_spin.setKeyboardTracking(False)
        self.scans_spin.valueChanged.connect(self.push_settings)
        form.addRow("Scans to average", self.scans_spin)

        self.boxcar_spin = QSpinBox()
        self.boxcar_spin.setRange(0, 25)
        self.boxcar_spin.setValue(0)
        self.boxcar_spin.setKeyboardTracking(False)
        self.boxcar_spin.valueChanged.connect(self.push_settings)
        form.addRow("Boxcar half-width", self.boxcar_spin)

        self.dark_correct_check = QCheckBox("Electric dark correction")
        self.dark_correct_check.toggled.connect(self.push_settings)
        form.addRow("", self.dark_correct_check)

        self.nl_correct_check = QCheckBox("Nonlinearity correction")
        self.nl_correct_check.toggled.connect(self.push_settings)
        form.addRow("", self.nl_correct_check)

        buttons = QHBoxLayout()
        self.stream_button = QPushButton("Start stream")
        self.stream_button.clicked.connect(self.toggle_stream)
        buttons.addWidget(self.stream_button)
        holder = QWidget()
        holder.setLayout(buttons)
        form.addRow("", holder)
        return box

    def _build_display_group(self):
        box = QGroupBox("Display")
        form = QFormLayout(box)

        self.mode_combo = QComboBox()
        for label, _ in DISPLAY_MODES:
            self.mode_combo.addItem(label)
        self.mode_combo.currentIndexChanged.connect(self._redraw_last)
        form.addRow("Show", self.mode_combo)

        self.autoscale_check = QCheckBox("Autoscale Y")
        self.autoscale_check.setChecked(True)
        self.autoscale_check.toggled.connect(self._apply_ranges)
        form.addRow("", self.autoscale_check)

        y_row = QHBoxLayout()
        self.ymin_spin = QDoubleSpinBox()
        self.ymin_spin.setRange(-1e6, 1e6)
        self.ymin_spin.setDecimals(3)
        self.ymin_spin.setValue(0.0)
        self.ymax_spin = QDoubleSpinBox()
        self.ymax_spin.setRange(-1e6, 1e6)
        self.ymax_spin.setDecimals(3)
        self.ymax_spin.setValue(65535.0)
        for spin in (self.ymin_spin, self.ymax_spin):
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._apply_ranges)
            y_row.addWidget(spin)
        holder = QWidget()
        holder.setLayout(y_row)
        form.addRow("Y min / max", holder)

        x_row = QHBoxLayout()
        self.xmin_spin = QDoubleSpinBox()
        self.xmin_spin.setRange(0.0, 2000.0)
        self.xmin_spin.setDecimals(1)
        self.xmin_spin.setValue(200.0)
        self.xmax_spin = QDoubleSpinBox()
        self.xmax_spin.setRange(0.0, 2000.0)
        self.xmax_spin.setDecimals(1)
        self.xmax_spin.setValue(1100.0)
        for spin in (self.xmin_spin, self.xmax_spin):
            spin.setKeyboardTracking(False)
            spin.valueChanged.connect(self._apply_ranges)
            x_row.addWidget(spin)
        holder = QWidget()
        holder.setLayout(x_row)
        form.addRow("X min / max (nm)", holder)

        self.full_range_button = QPushButton("Full wavelength range")
        self.full_range_button.clicked.connect(self.use_full_range)
        form.addRow("", self.full_range_button)

        self.overlay_check = QCheckBox("Overlay stored reference")
        self.overlay_check.toggled.connect(self._redraw_last)
        form.addRow("", self.overlay_check)
        return box

    def _build_reference_group(self):
        box = QGroupBox("Dark and reference")
        grid = QGridLayout(box)

        self.capture_frames_spin = QSpinBox()
        self.capture_frames_spin.setRange(1, 200)
        self.capture_frames_spin.setValue(10)
        grid.addWidget(QLabel("Frames to average"), 0, 0)
        grid.addWidget(self.capture_frames_spin, 0, 1)

        self.take_dark_button = QPushButton("Take dark")
        self.take_dark_button.clicked.connect(lambda: self.begin_capture("dark"))
        self.take_ref_button = QPushButton("Take reference")
        self.take_ref_button.clicked.connect(lambda: self.begin_capture("reference"))
        grid.addWidget(self.take_dark_button, 1, 0)
        grid.addWidget(self.take_ref_button, 1, 1)

        self.clear_dark_button = QPushButton("Clear dark")
        self.clear_dark_button.clicked.connect(lambda: self.clear_stored("dark"))
        self.clear_ref_button = QPushButton("Clear reference")
        self.clear_ref_button.clicked.connect(lambda: self.clear_stored("reference"))
        grid.addWidget(self.clear_dark_button, 2, 0)
        grid.addWidget(self.clear_ref_button, 2, 1)

        self.load_dark_button = QPushButton("Load dark...")
        self.load_dark_button.clicked.connect(lambda: self.load_stored("dark"))
        self.load_ref_button = QPushButton("Load reference...")
        self.load_ref_button.clicked.connect(lambda: self.load_stored("reference"))
        grid.addWidget(self.load_dark_button, 3, 0)
        grid.addWidget(self.load_ref_button, 3, 1)

        self.reference_info = QLabel("dark: none     reference: none")
        self.reference_info.setWordWrap(True)
        grid.addWidget(self.reference_info, 4, 0, 1, 2)
        return box

    def _build_logging_group(self):
        box = QGroupBox("Save to disk")
        form = QFormLayout(box)

        folder_row = QHBoxLayout()
        self.folder_edit = QLineEdit(os.getcwd())
        self.folder_button = QPushButton("...")
        self.folder_button.setMaximumWidth(32)
        self.folder_button.clicked.connect(self.choose_folder)
        folder_row.addWidget(self.folder_edit)
        folder_row.addWidget(self.folder_button)
        holder = QWidget()
        holder.setLayout(folder_row)
        form.addRow("Folder", holder)

        self.prefix_edit = QLineEdit("USB4000")
        form.addRow("File prefix", self.prefix_edit)

        self.interval_spin = QDoubleSpinBox()
        self.interval_spin.setRange(0.0, 3600.0)
        self.interval_spin.setDecimals(2)
        self.interval_spin.setValue(1.0)
        self.interval_spin.setSuffix(" s")
        self.interval_spin.setToolTip("0 = save every frame")
        form.addRow("Log interval", self.interval_spin)

        self.rollover_spin = QDoubleSpinBox()
        self.rollover_spin.setRange(0.0, 1440.0)
        self.rollover_spin.setDecimals(2)
        self.rollover_spin.setValue(0.0)
        self.rollover_spin.setSuffix(" min")
        self.rollover_spin.setToolTip("Start a new file this often. 0 = one file")
        form.addRow("New file every", self.rollover_spin)

        self.log_mode_combo = QComboBox()
        for label, _ in DISPLAY_MODES:
            self.log_mode_combo.addItem(label)
        form.addRow("Log", self.log_mode_combo)

        self.trim_check = QCheckBox("Only save a wavelength range")
        form.addRow("", self.trim_check)

        trim_row = QHBoxLayout()
        self.trim_min_spin = QDoubleSpinBox()
        self.trim_min_spin.setRange(0.0, 2000.0)
        self.trim_min_spin.setDecimals(1)
        self.trim_min_spin.setValue(380.0)
        self.trim_max_spin = QDoubleSpinBox()
        self.trim_max_spin.setRange(0.0, 2000.0)
        self.trim_max_spin.setDecimals(1)
        self.trim_max_spin.setValue(750.0)
        trim_row.addWidget(self.trim_min_spin)
        trim_row.addWidget(self.trim_max_spin)
        holder = QWidget()
        holder.setLayout(trim_row)
        form.addRow("Save range (nm)", holder)

        self.log_button = QPushButton("Start logging")
        self.log_button.clicked.connect(self.toggle_logging)
        form.addRow("", self.log_button)

        self.snapshot_button = QPushButton("Save spectrum now")
        self.snapshot_button.clicked.connect(self.save_snapshot_now)
        form.addRow("", self.snapshot_button)

        self.log_info = QLabel("not logging")
        self.log_info.setWordWrap(True)
        form.addRow("", self.log_info)
        return box

    # ------------------------------------------------------- device handling
    @Slot()
    def scan_devices(self):
        self.device_combo.clear()
        self._devices = []
        if self.simulate_check.isChecked():
            self.device_combo.addItem("simulated USB4000")
            self.statusBar().showMessage("simulated device selected")
            return
        try:
            usb4000.use_backend(self.backend_combo.currentText())
        except BackendLockedError as exc:
            # seabreeze caches its backend at first import - put the combo back
            # so it shows what is really loaded, and say what to do.
            active = usb4000.active_backend()
            if active:
                self.backend_combo.blockSignals(True)
                self.backend_combo.setCurrentText(active)
                self.backend_combo.blockSignals(False)
            QMessageBox.information(self, "Restart to change backend", str(exc))
            self.statusBar().showMessage(str(exc))
        except SpectrometerError as exc:
            self.statusBar().showMessage(f"backend not available: {exc}")

        try:
            self._devices = usb4000.list_spectrometers()
        except SpectrometerError as exc:
            self.device_combo.addItem("none found")
            self.statusBar().showMessage(str(exc))
            return
        if not self._devices:
            self.device_combo.addItem("none found")
            self.statusBar().showMessage(
                "No spectrometer found - seabreeze needs the device bound to WinUSB. "
                "If LabVIEW/NI-VISA or OmniDriver currently owns it, press Diagnostics."
            )
            return
        for device in self._devices:
            self.device_combo.addItem(
                f"{getattr(device, 'model', '?')} ({getattr(device, 'serial_number', '?')})"
            )
        loaded = usb4000.active_backend()
        if loaded:
            # 'auto' may have settled on either backend - show which one won.
            self.backend_combo.blockSignals(True)
            self.backend_combo.setCurrentText(loaded)
            self.backend_combo.blockSignals(False)
        self.statusBar().showMessage(
            f"{len(self._devices)} spectrometer(s) found"
            + (f" via {loaded}" if loaded else "")
        )

    @Slot()
    def show_diagnostics(self):
        try:
            report = usb4000.diagnostics()
        except Exception as exc:                              # pragma: no cover
            report = f"could not produce a report: {exc}"
        box = QMessageBox(self)
        box.setWindowTitle("Spectrometer diagnostics")
        box.setText("What this Python environment can see:")
        box.setDetailedText(report)
        box.setIcon(QMessageBox.Information)
        mono = QFont()
        mono.setStyleHint(QFont.Monospace)
        mono.setFamily("Consolas")
        box.setFont(mono)
        box.exec()

    @Slot()
    def toggle_connection(self):
        if self._spec is None:
            self.connect_device()
        else:
            self.disconnect_device()

    def connect_device(self):
        simulate = self.simulate_check.isChecked()
        try:
            if simulate:
                spec = SimulatedUSB4000()
            else:
                index = self.device_combo.currentIndex()
                if not self._devices:
                    raise SpectrometerError(
                        "No spectrometer to connect to - press Rescan, or tick "
                        "'Simulated device' to work without hardware."
                    )
                spec = USB4000(self._devices[max(0, index)])
            spec.open()
        except SpectrometerError as exc:
            QMessageBox.warning(self, "Could not connect", str(exc))
            self.statusBar().showMessage(str(exc))
            return
        except Exception as exc:
            QMessageBox.warning(self, "Could not connect", str(exc))
            return

        self._spec = spec
        self._wavelengths = np.asarray(spec.wavelengths, dtype=float)
        info = spec.info()

        lo_ms = max(0.01, info["integration_min_us"] / 1000.0)
        hi_ms = min(60000.0, info["integration_max_us"] / 1000.0)
        self.integration_spin.setRange(lo_ms, hi_ms)
        self.integration_spin.setValue(min(max(100.0, lo_ms), hi_ms))

        self.ymax_spin.setValue(info["saturation_counts"])
        self.xmin_spin.setValue(info["wavelength_min_nm"])
        self.xmax_spin.setValue(info["wavelength_max_nm"])

        self.device_info.setText(
            f"{info['model']}  serial {info['serial_number']}\n"
            f"{info['pixels']} pixels, {info['wavelength_min_nm']:.1f}"
            f" - {info['wavelength_max_nm']:.1f} nm"
        )

        self._start_worker()
        self._set_connected(True)
        self._apply_ranges()
        self.push_settings()
        self.statusBar().showMessage(f"connected to {info['model']}")

    def disconnect_device(self):
        self.stop_logging_if_running()
        self.stop_stream_if_running()
        if self._stop_worker() and self._spec is not None:
            self._spec.close()
        self._spec = None
        self._last_raw = None
        self.device_info.setText("not connected")
        self._set_connected(False)
        self.statusBar().showMessage("disconnected")

    def _set_connected(self, connected):
        for widget in (
            self.stream_button,
            self.integration_spin,
            self.scans_spin,
            self.boxcar_spin,
            self.dark_correct_check,
            self.nl_correct_check,
            self.take_dark_button,
            self.take_ref_button,
            self.log_button,
            self.snapshot_button,
        ):
            widget.setEnabled(connected)
        self.connect_button.setText("Disconnect" if connected else "Connect")
        self.backend_combo.setEnabled(not connected)
        self.simulate_check.setEnabled(not connected)
        self.device_combo.setEnabled(not connected)
        self.scan_button.setEnabled(not connected)

    # --------------------------------------------------------------- worker
    def _start_worker(self):
        self._thread = QThread(self)
        self._worker = AcquisitionWorker(self._spec)
        self._worker.moveToThread(self._thread)

        self._worker.frame.connect(self.on_frame)
        self._worker.error.connect(self.on_worker_error)
        self._worker.note.connect(lambda msg: self.statusBar().showMessage(msg))
        self._worker.stopped.connect(self.on_stream_stopped)
        self._worker.log_status.connect(self.on_log_status)
        self._worker.log_closed.connect(self.on_log_closed)

        self.requestStart.connect(self._worker.start)
        self.requestStop.connect(self._worker.stop)
        self.requestShutdown.connect(self._worker.shutdown)
        self.requestSettings.connect(self._worker.apply_settings)
        self.requestReferences.connect(self._worker.set_references)
        self.requestStartLogging.connect(self._worker.start_logging)
        self.requestStopLogging.connect(self._worker.stop_logging)

        self._thread.start()

    def _stop_worker(self):
        """
        Shut the acquisition thread down. Returns False if it was still busy.

        A read in progress blocks for up to (integration time x scans), so the
        caller must not close the device until this returns True.
        """
        if self._thread is None:
            return True
        self.requestShutdown.emit()
        self._thread.quit()
        timeout_ms = int(
            2000 + self.integration_spin.value() * max(1, self.scans_spin.value()) * 1.5
        )
        finished = self._thread.wait(min(timeout_ms, 60000))
        if not finished:
            self.statusBar().showMessage(
                "the spectrometer is still finishing a read - leaving it open"
            )
            return False
        self._worker = None
        self._thread = None
        return True

    @Slot()
    def toggle_stream(self):
        if self._streaming:
            self.requestStop.emit()
            self.stream_button.setText("Start stream")
            self._streaming = False
            self.statusBar().showMessage("stream stopped")
        else:
            if self._spec is None:
                return
            self.push_settings()
            self._frame_count = 0
            self._fps_t0 = time.time()
            self._streaming = True
            self.stream_button.setText("Stop stream")
            self.requestStart.emit()
            self.statusBar().showMessage("streaming")

    def stop_stream_if_running(self):
        if self._streaming:
            self.requestStop.emit()
            self._streaming = False
            self.stream_button.setText("Start stream")

    @Slot()
    def on_stream_stopped(self):
        self._streaming = False
        self.stream_button.setText("Start stream")

    @Slot(str)
    def on_worker_error(self, message):
        self._streaming = False
        self.stream_button.setText("Start stream")
        self.statusBar().showMessage(message)
        QMessageBox.warning(self, "Spectrometer error", message)

    @Slot()
    def push_settings(self):
        if self._worker is None:
            return
        self.requestSettings.emit(
            {
                "integration_us": int(round(self.integration_spin.value() * 1000.0)),
                "scans": self.scans_spin.value(),
                "boxcar": self.boxcar_spin.value(),
                "correct_dark": self.dark_correct_check.isChecked(),
                "correct_nonlinearity": self.nl_correct_check.isChecked(),
            }
        )

    # ---------------------------------------------------------------- frames
    @Slot(object, float, int)
    def on_frame(self, counts, timestamp, scans):
        self._last_raw = np.asarray(counts, dtype=float)
        self._frame_count += 1

        if self._capture is not None:
            self._accumulate_capture(self._last_raw)

        now = time.time()
        if (now - self._last_redraw) >= self._redraw_min_interval:
            self._last_redraw = now
            self._redraw_last()
            self._update_readout(scans)

    def _current_mode(self):
        return DISPLAY_MODES[self.mode_combo.currentIndex()][1]

    @Slot()
    def _redraw_last(self):
        if self._last_raw is None or self._wavelengths is None:
            return
        mode = self._current_mode()
        values, label, problem = spectrum_in_mode(
            self._last_raw, self._dark, self._reference, mode
        )
        self.plot.set_y_label(label)
        self.plot.update_curve(self._wavelengths, values)

        if self.overlay_check.isChecked() and self._reference is not None and mode in (
            "raw",
            "dark",
        ):
            ref = self._reference if mode == "raw" else self._reference - (
                self._dark if self._dark is not None else 0.0
            )
            self.plot.set_overlay(self._wavelengths, ref, "reference")
        else:
            self.plot.clear_overlay()

        if problem:
            self.statusBar().showMessage(f"{dict(DISPLAY_MODES).get(mode, mode)}: {problem}")

    def _update_readout(self, scans=1):
        if self._last_raw is None:
            return
        raw = self._last_raw
        peak_index = int(np.nanargmax(raw))
        peak_nm = float(self._wavelengths[peak_index])
        peak_counts = float(raw[peak_index])
        saturation = getattr(self._spec, "saturation_counts", 65535.0)

        elapsed = time.time() - self._fps_t0
        fps = self._frame_count / elapsed if elapsed > 0 else 0.0

        parts = [
            f"peak {peak_nm:7.2f} nm   max {peak_counts:8.0f} counts "
            f"({100.0 * peak_counts / saturation:5.1f} % full scale)",
            f"{fps:5.2f} frames/s   {scans} scan(s) averaged",
        ]
        if peak_counts >= saturation * SATURATION_WARN_FRACTION:
            parts.append("SATURATING - reduce integration time")
        if self._capture is not None:
            parts.append(
                f"capturing {self._capture['kind']}: "
                f"{self._capture['count']}/{self._capture['n']}"
            )
        self.readout.setText("    |    ".join(parts))

    # --------------------------------------------------------------- ranges
    @Slot()
    def _apply_ranges(self):
        if self.autoscale_check.isChecked():
            self.plot.auto_y()
        else:
            lo, hi = self.ymin_spin.value(), self.ymax_spin.value()
            if hi > lo:
                self.plot.set_y_range(lo, hi)
        lo, hi = self.xmin_spin.value(), self.xmax_spin.value()
        if hi > lo:
            self.plot.set_x_range(lo, hi)
        self.ymin_spin.setEnabled(not self.autoscale_check.isChecked())
        self.ymax_spin.setEnabled(not self.autoscale_check.isChecked())

    @Slot()
    def use_full_range(self):
        if self._wavelengths is None:
            return
        self.xmin_spin.setValue(float(self._wavelengths[0]))
        self.xmax_spin.setValue(float(self._wavelengths[-1]))
        self._apply_ranges()

    # ------------------------------------------------- dark and reference
    def begin_capture(self, kind):
        if not self._streaming:
            QMessageBox.information(
                self,
                "Start the stream first",
                f"Start streaming before taking a {kind} spectrum.",
            )
            return
        self._capture = {
            "kind": kind,
            "n": int(self.capture_frames_spin.value()),
            "count": 0,
            "acc": None,
        }
        self.statusBar().showMessage(f"capturing {kind} spectrum...")

    def _accumulate_capture(self, raw):
        cap = self._capture
        cap["acc"] = raw.copy() if cap["acc"] is None else cap["acc"] + raw
        cap["count"] += 1
        if cap["count"] < cap["n"]:
            return
        mean = cap["acc"] / cap["count"]
        if cap["kind"] == "dark":
            self._dark = mean
        else:
            self._reference = mean
        self._capture = None
        self._push_references()
        self.statusBar().showMessage(
            f"{cap['kind']} spectrum stored ({cap['count']} frames averaged)"
        )

    def clear_stored(self, kind):
        if kind == "dark":
            self._dark = None
        else:
            self._reference = None
        self._push_references()
        self._redraw_last()

    def load_stored(self, kind):
        path, _ = QFileDialog.getOpenFileName(
            self, f"Load {kind} spectrum", self.folder_edit.text(), "CSV files (*.csv)"
        )
        if not path:
            return
        try:
            counts = read_snapshot_column(path, "counts")
        except Exception as exc:
            QMessageBox.warning(
                self,
                "Could not load",
                f"{path}\n\n{exc}\n\nExpected a single-spectrum CSV saved by "
                "'Save spectrum now'.",
            )
            return
        if self._wavelengths is not None and counts.size != self._wavelengths.size:
            QMessageBox.warning(
                self,
                "Wrong number of pixels",
                f"That file has {counts.size} points but the device has "
                f"{self._wavelengths.size}.",
            )
            return
        if kind == "dark":
            self._dark = counts
        else:
            self._reference = counts
        self._push_references()
        self._redraw_last()
        self.statusBar().showMessage(f"{kind} spectrum loaded from {os.path.basename(path)}")

    def _push_references(self):
        dark_text = "none" if self._dark is None else f"stored (max {self._dark.max():.0f})"
        ref_text = (
            "none" if self._reference is None else f"stored (max {self._reference.max():.0f})"
        )
        self.reference_info.setText(f"dark: {dark_text}     reference: {ref_text}")
        self.requestReferences.emit(self._dark, self._reference)

    # -------------------------------------------------------------- logging
    @Slot()
    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "Folder for saved spectra", self.folder_edit.text()
        )
        if folder:
            self.folder_edit.setText(folder)

    def _save_mask(self):
        if not self.trim_check.isChecked() or self._wavelengths is None:
            return None
        lo, hi = self.trim_min_spin.value(), self.trim_max_spin.value()
        if hi <= lo:
            return None
        mask = (self._wavelengths >= lo) & (self._wavelengths <= hi)
        return mask if mask.any() else None

    def _file_meta(self):
        meta = {}
        if self._spec is not None:
            info = self._spec.info()
            meta.update(
                {
                    "model": info["model"],
                    "serial_number": info["serial_number"],
                    "pixels_on_detector": info["pixels"],
                    "integration_time_ms": f"{self.integration_spin.value():.3f}",
                    "scans_averaged": self.scans_spin.value(),
                    "boxcar_half_width": self.boxcar_spin.value(),
                    "electric_dark_correction": self.dark_correct_check.isChecked(),
                    "nonlinearity_correction": self.nl_correct_check.isChecked(),
                    "dark_spectrum_stored": self._dark is not None,
                    "reference_spectrum_stored": self._reference is not None,
                }
            )
        return meta

    @Slot()
    def toggle_logging(self):
        if self.log_button.text().startswith("Stop"):
            self.requestStopLogging.emit()
            self.log_button.setText("Start logging")
            return

        folder = self.folder_edit.text().strip()
        if not os.path.isdir(folder):
            QMessageBox.warning(self, "No such folder", f"{folder} does not exist.")
            return
        if not self._streaming:
            self.toggle_stream()

        mode = DISPLAY_MODES[self.log_mode_combo.currentIndex()][1]
        value_label = {
            "raw": "counts",
            "dark": "counts (dark corrected)",
            "transmittance": "transmittance (%)",
            "absorbance": "absorbance",
        }[mode]
        if mode in ("transmittance", "absorbance") and self._reference is None:
            QMessageBox.warning(
                self,
                "No reference spectrum",
                f"Take a reference spectrum before logging {value_label}.",
            )
            return

        self.requestStartLogging.emit(
            {
                "folder": folder,
                "prefix": self.prefix_edit.text().strip() or "USB4000",
                "interval_s": self.interval_spin.value(),
                "rollover_min": self.rollover_spin.value(),
                "mode": mode,
                "value_label": value_label,
                "mask": self._save_mask(),
                "meta": self._file_meta(),
            }
        )
        self.log_button.setText("Stop logging")

    def stop_logging_if_running(self):
        if self.log_button.text().startswith("Stop"):
            self.requestStopLogging.emit()
            self.log_button.setText("Start logging")

    @Slot(str, int)
    def on_log_status(self, path, rows):
        if not path:
            self.log_info.setText("not logging")
            return
        size = ""
        try:
            size = f", {os.path.getsize(path) / 1e6:.2f} MB"
        except OSError:
            pass
        self.log_info.setText(f"logging to {os.path.basename(path)}\n{rows} spectra{size}")

    @Slot(str, int)
    def on_log_closed(self, path, rows):
        if not path:
            self.log_info.setText("not logging")
            return
        self.log_info.setText(f"finished {os.path.basename(path)}\n{rows} spectra written")
        self.statusBar().showMessage(f"logging stopped - {rows} spectra in {os.path.basename(path)}")

    @Slot()
    def save_snapshot_now(self):
        if self._last_raw is None:
            QMessageBox.information(
                self, "Nothing to save", "Start the stream and acquire a spectrum first."
            )
            return
        folder = self.folder_edit.text().strip()
        if not os.path.isdir(folder):
            QMessageBox.warning(self, "No such folder", f"{folder} does not exist.")
            return
        prefix = self.prefix_edit.text().strip() or "USB4000"
        path = os.path.join(folder, f"{prefix}_spectrum_{_timestamp_for_filename()}.csv")
        try:
            save_snapshot(
                path,
                self._wavelengths,
                self._last_raw,
                dark=self._dark,
                reference=self._reference,
                meta=self._file_meta(),
            )
        except OSError as exc:
            QMessageBox.warning(self, "Could not save", str(exc))
            return
        self.statusBar().showMessage(f"saved {os.path.basename(path)}")
        self.log_info.setText(f"saved {os.path.basename(path)}")

    # -------------------------------------------------------------- closing
    def closeEvent(self, event):
        try:
            self.stop_logging_if_running()
            self.stop_stream_if_running()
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
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="start with the simulated spectrometer selected (no hardware needed)",
    )
    parser.add_argument(
        "--backend",
        default="auto",
        choices=["auto", "cseabreeze", "pyseabreeze"],
        help="seabreeze backend to use",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow(simulate=args.simulate, backend=args.backend)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
