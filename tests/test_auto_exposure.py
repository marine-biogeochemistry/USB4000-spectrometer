import os, sys, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
import numpy as np
from PySide6.QtWidgets import QApplication, QMessageBox
import USB4000_abs_gui as gui

def pump(app, s):
    end = time.time() + s
    while time.time() < end:
        app.processEvents(); time.sleep(0.005)

app = QApplication.instance() or QApplication([])
asked = []
QMessageBox.exec = lambda self: QMessageBox.Ok  # opening prompt answers Ok
QMessageBox.information = staticmethod(lambda *a, **k: asked.append(("info", a[1])) or 0)
QMessageBox.warning = staticmethod(lambda *a, **k: 0)
QMessageBox.question = staticmethod(
    lambda *a, **k: asked.append(("question", a[1])) or QMessageBox.Yes)

w = gui.MainWindow(simulate=True); w.show(); pump(app, 0.3)
w.connect_device(); w.sp_avg.setValue(1); w.push_settings(); pump(app, 0.3)

def run(label, setup, start_ms, seconds=30.0):
    setup()
    w.sp_exposure.setValue(start_ms); w.push_settings(); pump(app, 0.4)
    w.log_view.clear(); asked.clear()
    w.on_auto_exposure(); pump(app, seconds)
    lines = [l.split("] ", 1)[-1] for l in w.log_view.toPlainText().splitlines()
             if "Auto exposure" in l or "Dark" in l]
    print(f"\n--- {label} (from {start_ms} ms) ---")
    for l in lines: print("   ", l)
    return lines

# normal: blank in the beam
lines = run("BLANK, lamp on", lambda: w.rb_sim_blank.setChecked(True), 8.0)
steps = [l for l in lines if "ms -> peak" in l]
assert any("settled at" in l for l in lines), "should settle"
assert len(steps) <= 4, ("too many probes", len(steps))
peak_pct = float(steps[-1].split("(")[1].split(" %")[0])
assert 50 <= peak_pct <= 75, ("peak should land near 65 %", peak_pct)
assert any(k == "question" for k, _ in asked), "should offer to take the dark"
assert w._dark is not None, "dark should have been taken"
assert any(k == "info" for k, _ in asked), "should prompt to restore the light"
print("   -> probes:", len(steps), "| final peak:", peak_pct, "%",
      "| dark taken:", w._dark is not None)

# starting badly over-exposed
w._dark = None
lines = run("BLANK, starting at 2000 ms", lambda: w.rb_sim_blank.setChecked(True), 2000.0)
steps = [l for l in lines if "ms -> peak" in l]
assert any("settled at" in l for l in lines), lines
print("   -> recovered from saturation in", len(steps), "probes")

# no light at all
w._dark = None
lines = run("LAMP BLOCKED", lambda: w.rb_sim_dark.setChecked(True), 8.0)
assert any("too dim" in l for l in lines), lines
steps = [l for l in lines if "ms -> peak" in l]
assert len(steps) <= 4, ("should give up quickly", len(steps))
print("   -> gave up after", len(steps), "probes with a 'too dim' verdict")

w.close(); pump(app, 0.4)
print("\nAUTO-EXPOSURE v1.5 TEST PASSED")
