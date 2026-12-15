"""Headless exercise of the USB4000 GUI against the simulated spectrometer."""
import os, sys, time, tempfile, glob, tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import numpy as np
from PySide6.QtWidgets import QApplication

import USB4000_monitor_gui as gui


def pump(app, seconds):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


def main():
    app = QApplication.instance() or QApplication([])
    out = tempfile.mkdtemp(prefix="usb4000_test_")
    w = gui.MainWindow(simulate=True)
    w.show()
    pump(app, 0.3)

    print("plot backend:", w.plot._backend)

    # diagnostics dialog must build without raising (stub out the modal exec)
    from PySide6.QtWidgets import QMessageBox
    QMessageBox.exec = lambda self: 0
    QMessageBox.information = staticmethod(lambda *a, **k: 0)
    QMessageBox.warning = staticmethod(lambda *a, **k: 0)
    w.show_diagnostics()
    print("diagnostics dialog ok")

    # changing backend after seabreeze has loaded must warn, not silently fail
    w.simulate_check.setChecked(False)
    w.backend_combo.setCurrentText("cseabreeze")
    w.scan_devices()
    w.backend_combo.setCurrentText("pyseabreeze")
    w.scan_devices()
    print("backend after lock attempt:", w.backend_combo.currentText())
    w.simulate_check.setChecked(True)
    w.scan_devices()

    w.connect_device()
    assert w._spec is not None, "did not connect"
    print("connected:", w._spec.model, w._spec.pixels, "pixels")

    w.integration_spin.setValue(20.0)
    w.scans_spin.setValue(2)
    w.boxcar_spin.setValue(3)
    pump(app, 0.2)

    w.toggle_stream()
    pump(app, 2.0)
    assert w._last_raw is not None, "no frames arrived"
    print("frames received:", w._frame_count)
    print("readout:", w.readout.text())

    # dark + reference capture
    w.capture_frames_spin.setValue(3)
    w.begin_capture("dark")
    pump(app, 1.5)
    assert w._dark is not None, "dark not captured"
    w.begin_capture("reference")
    pump(app, 1.5)
    assert w._reference is not None, "reference not captured"
    print("reference info:", w.reference_info.text())

    # every display mode must redraw without error
    for i in range(w.mode_combo.count()):
        w.mode_combo.setCurrentIndex(i)
        pump(app, 0.4)
        print("  mode ok:", w.mode_combo.currentText())

    # manual ranges and overlay
    w.autoscale_check.setChecked(False)
    w.overlay_check.setChecked(True)
    w.xmin_spin.setValue(400.0)
    w.xmax_spin.setValue(700.0)
    pump(app, 0.4)
    w.use_full_range()
    w.autoscale_check.setChecked(True)
    pump(app, 0.2)

    # logging, raw counts, trimmed range
    w.folder_edit.setText(out)
    w.prefix_edit.setText("TEST")
    w.interval_spin.setValue(0.0)
    w.trim_check.setChecked(True)
    w.trim_min_spin.setValue(400.0)
    w.trim_max_spin.setValue(700.0)
    w.log_mode_combo.setCurrentIndex(0)
    w.toggle_logging()
    pump(app, 2.5)
    w.toggle_logging()
    pump(app, 0.3)
    print("log info:", w.log_info.text().replace("\n", " | "))

    # logging absorbance
    w.log_mode_combo.setCurrentIndex(3)
    w.trim_check.setChecked(False)
    w.interval_spin.setValue(0.1)
    w.toggle_logging()
    pump(app, 2.0)
    w.toggle_logging()
    pump(app, 0.3)

    # snapshot
    w.save_snapshot_now()
    pump(app, 0.3)

    # rollover
    w.prefix_edit.setText("ROLL")
    w.rollover_spin.setValue(0.03)   # 1.8 s
    w.interval_spin.setValue(0.0)
    w.log_mode_combo.setCurrentIndex(0)
    w.toggle_logging()
    pump(app, 4.0)
    w.toggle_logging()
    pump(app, 0.3)

    w.close()
    pump(app, 0.5)

    snapshot_path = [None]
    files = sorted(glob.glob(os.path.join(out, "*.csv")))
    print(f"\n{len(files)} files written to {out}")
    for f in files:
        print("   ", os.path.basename(f))
    for f in files:
        size = os.path.getsize(f)
        with open(f) as fh:
            lines = fh.readlines()
        ncomment = sum(1 for l in lines if l.startswith("#"))
        header = lines[ncomment].strip().split(",")
        body = [l for l in lines[ncomment + 1:] if l.strip()]
        print(f"  {os.path.basename(f):42s} {size/1024:8.1f} kB  "
              f"{ncomment} meta, {len(header)} cols, {len(body)} rows")
        # verify it parses numerically
        if "spectrum_" in os.path.basename(f):
            wl = gui.read_snapshot_column(f, "wavelength_nm")
            counts = gui.read_snapshot_column(f, "counts")
            absb = gui.read_snapshot_column(f, "absorbance")
            assert wl.size == 3648, wl.size
            assert np.isfinite(counts).all()
            print("     snapshot columns:", header)
            print("     wavelengths %.1f-%.1f nm, counts %.0f..%.0f"
                  % (wl[0], wl[-1], np.nanmin(counts), np.nanmax(counts)))
            print("     absorbance finite points:", int(np.isfinite(absb).sum()))
            snapshot_path[0] = f
        else:
            arr = np.genfromtxt(f, delimiter=",", comments="#",
                                skip_header=ncomment + 1,
                                usecols=range(4, len(header)))
            assert arr.ndim == 2 and arr.shape[0] == len(body), arr.shape
            assert np.isfinite(arr).any()
            wl = np.array([float(h) for h in header[4:]])
            print(f"     wavelengths {wl[0]:.1f}-{wl[-1]:.1f} nm, "
                  f"values {np.nanmin(arr):.4g}..{np.nanmax(arr):.4g}")

    # reuse a saved spectrum as a dark reference, as the GUI's Load button does
    assert snapshot_path[0], "no snapshot written"
    w2 = gui.MainWindow(simulate=True)
    w2.connect_device()
    w2._dark = gui.read_snapshot_column(snapshot_path[0], "counts")
    w2._push_references()
    pump(app, 0.2)
    print("\nreload check:", w2.reference_info.text())
    w2.close()
    pump(app, 0.3)

    rolls = [f for f in files if "ROLL" in f]
    print(f"\nrollover produced {len(rolls)} files (expected >= 2)")
    print("\nSMOKE TEST PASSED")


if __name__ == "__main__":
    main()
