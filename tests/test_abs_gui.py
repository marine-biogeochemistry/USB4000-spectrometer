"""Headless exercise of USB4000_abs_gui.py against the simulated spectrometer."""
import os, sys, time, tempfile, glob, tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

import numpy as np
from PySide6.QtWidgets import QApplication, QMessageBox, QFileDialog

import USB4000_abs_gui as gui


def pump(app, seconds):
    end = time.time() + seconds
    while time.time() < end:
        app.processEvents()
        time.sleep(0.005)


def main():
    app = QApplication.instance() or QApplication([])
    # The opening prompt before auto exposure is a constructed
    # QMessageBox, so exec() must answer Ok rather than 0.
    QMessageBox.exec = lambda self: QMessageBox.Ok
    QMessageBox.information = staticmethod(lambda *a, **k: 0)
    QMessageBox.warning = staticmethod(lambda *a, **k: 0)
    # The dark prompt after auto exposure is modal; answer No so this test
    # keeps taking its own dark/reference/sample in the order it expects.
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.No)

    out = tempfile.mkdtemp(prefix="usb4000_abs_")
    w = gui.MainWindow(simulate=True)
    w.show()
    pump(app, 0.3)

    # ---- pure-function checks, where the right answer is known ----
    wl = np.linspace(400.0, 700.0, 601)
    ref = np.full_like(wl, 10000.0)
    dark = np.full_like(wl, 1000.0)
    smp = np.full_like(wl, 1000.0 + 9000.0 / 10.0)    # 10 % T -> A = 1
    a = gui.absorbance(dark, ref, smp)
    assert np.allclose(a, 1.0), a[:3]
    print("absorbance math ok: 10 % transmission ->", round(float(a[0]), 6))

    assert np.isnan(gui.absorbance(dark, ref, dark))[0], "zero signal must be nan"
    print("zero-signal guard ok (nan, not inf)")

    band = gui.band_value(wl, a, 434.0, 1.0)
    assert abs(band - 1.0) < 1e-9, band
    print("band averaging ok:", round(band, 6))

    # ---- the GUI against the simulated device ----
    w.connect_device()
    assert w._spec is not None, "did not connect"
    print("connected:", w._spec.model, w._spec.pixels, "px")

    w.sp_avg.setValue(1)
    w.push_settings()
    pump(app, 0.3)

    # auto exposure
    start_ms = w.sp_exposure.value()
    w.on_auto_exposure()
    pump(app, 12.0)
    end_ms = w.sp_exposure.value()
    print(f"auto exposure: {start_ms:.2f} ms -> {end_ms:.2f} ms")
    assert end_ms != start_ms, "auto exposure did not move the integration time"

    # live preview
    w.toggle_preview()
    pump(app, 1.5)
    assert w._last_live is not None, "no preview frames"
    print("live preview:", w.lbl_live.text())
    w.toggle_preview()
    pump(app, 0.5)

    # grabs, driving the simulated beam state the way a person would
    assert w.grp_sim.isVisible(), "simulation controls should show on the sim device"
    for kind, radio in (("dark", w.rb_sim_dark),
                        ("reference", w.rb_sim_blank),
                        ("sample", w.rb_sim_sample)):
        radio.setChecked(True)
        pump(app, 0.2)
        w.on_grab(kind)
        pump(app, 2.0)
    assert w._dark is not None and w._reference is not None and w._sample is not None
    assert w._absorbance is not None, "absorbance not computed"
    finite = int(np.isfinite(w._absorbance).sum())
    print(f"grabs ok; absorbance finite at {finite}/{w._absorbance.size} pixels")
    assert finite > 1000

    # a live trace must not survive the preview being stopped
    assert not w.spectra_canvas.l_live.get_visible(), \
        "live trace still drawn after the preview stopped"
    print("live trace cleared on stop: ok")

    w.spectra_canvas.figure.savefig(os.path.join(tempfile.gettempdir(), "abs_gui_plot.png"), dpi=90)
    print("figure rendered with data")

    # the min-signal threshold must cut the out-of-range noise
    w.sp_min_signal.setValue(0.0)
    pump(app, 0.5)
    wide = int(np.isfinite(w._absorbance).sum())
    lo_a, hi_a = np.nanmin(w._absorbance), np.nanmax(w._absorbance)
    w.sp_min_signal.setValue(1.0)
    pump(app, 0.5)
    narrow = int(np.isfinite(w._absorbance).sum())
    lo_b, hi_b = np.nanmin(w._absorbance), np.nanmax(w._absorbance)
    print(f"min-signal 0 %%: {wide} px, A {lo_a:.2f}..{hi_a:.2f}")
    print(f"min-signal 1 %%: {narrow} px, A {lo_b:.2f}..{hi_b:.2f}")
    assert narrow < wide, "threshold did not drop any pixels"
    assert hi_b < hi_a, "threshold did not calm the absorbance range"

    # band markers move
    w.sp_band1.setValue(450.0)
    w.sp_halfwidth.setValue(2.0)
    pump(app, 0.4)
    labels = [w.tbl_meas.item(r, 0).text() for r in range(w.tbl_meas.rowCount())]
    print("measurement table rows:", labels)
    assert "450.0" in labels[0]
    raw_labels = [w.tbl_raw.item(r, 0).text() for r in range(w.tbl_raw.rowCount())]
    print("raw table rows:", raw_labels)
    raw_cells = [w.tbl_raw.item(0, c).text() for c in range(1, 4)]
    print("raw counts at band 1 (dark/ref/sample):", raw_cells)
    assert all(c != "--" for c in raw_cells), raw_cells
    pct = [w.tbl_meas.item(r, 3).text() for r in range(3)]
    print("%T column:", pct)
    assert all(p != "--" for p in pct), pct
    print("ratio label:", w.lbl_ratio.text())
    assert w.chk_band_tables.isChecked() and w._band_tables.isVisible()
    w.chk_band_tables.setChecked(False)
    pump(app, 0.3)
    assert not w._band_tables.isVisible()
    w.chk_band_tables.setChecked(True)
    pump(app, 0.3)

    # band values must now recover the simulated bands
    w.sp_band1.setValue(434.0)
    w.sp_halfwidth.setValue(2.0)
    pump(app, 0.3)
    vals = w.band_values()
    print("band values (A434, A578, Abase, c434, c578, ratio):",
          ["%.4f" % v for v in vals])
    assert all(np.isfinite(v) for v in vals), vals
    assert 0.01 < vals[0] < 1.0, "A434 should be a real absorbance"
    assert 0.01 < vals[1] < 1.0, "A578 should be a real absorbance"
    assert abs(vals[2]) < 0.05, "baseline at 690 nm should be near zero"
    off_band = gui.band_value(w._wavelengths, w._absorbance, 520.0, 2.0)
    assert abs(off_band) < 0.05, ("520 nm sits between the bands", off_band)
    print("  off-band check at 520 nm: %.4f" % off_band)

    # save
    w.ed_folder.setText(out)
    w.ed_sample_name.setText("test run 1")
    w.ed_notes.setText("headless check")
    w.save_measurement()
    pump(app, 0.4)
    files = glob.glob(os.path.join(out, "*.csv"))
    assert files, "nothing saved"
    path = files[0]
    with open(path) as fh:
        lines = fh.readlines()
    meta = [l for l in lines if l.startswith("#")]
    header = [l for l in lines if not l.startswith("#")][0].strip().split(",")
    body = [l for l in lines if not l.startswith("#")][1:]
    print(f"saved {os.path.basename(path)}: {len(meta)} meta, "
          f"{len(header)} cols, {len(body)} rows")
    print("  columns:", header)
    assert header == ["wavelength_nm", "dark_counts", "reference_counts",
                      "sample_counts", "absorbance"], header
    assert len(body) == w._wavelengths.size
    arr = np.genfromtxt(path, delimiter=",", comments="#", skip_header=len(meta) + 1)
    assert arr.shape == (w._wavelengths.size, 5), arr.shape
    assert np.isfinite(arr[:, :4]).all(), "raw columns should all be finite"
    keys = [l.split("=")[0].strip("# ").strip() for l in meta if "=" in l]
    for need in ("integration_time_ms", "A_band1", "ratio_band1_band2", "notes"):
        assert need in keys, need
    print("  header keys present:", len(keys))

    # clear
    w.clear_stored()
    pump(app, 0.3)
    assert w._absorbance is None and w._dark is None
    print("clear ok;", w.lbl_stored.text().replace("\n", " | "))

    # x-range control
    w.chk_spec_xauto.setChecked(False)
    w.sp_spec_xlo.setValue(400.0)
    w.sp_spec_xhi.setValue(700.0)
    pump(app, 0.4)
    lo, hi = w.spectra_canvas.ax_abs.get_xlim()
    assert abs(lo - 400.0) < 1e-6 and abs(hi - 700.0) < 1e-6, (lo, hi)
    print(f"x-range clamp ok: {lo:.0f}-{hi:.0f} nm")
    w.chk_spec_xauto.setChecked(True)
    pump(app, 0.3)

    w.close()
    pump(app, 0.5)
    print("\nABS GUI TEST PASSED")


if __name__ == "__main__":
    main()
