import os, sys, time
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox
import USB4000_abs_gui as gui

def pump(app, s):
    end = time.time() + s
    while time.time() < end:
        app.processEvents(); time.sleep(0.005)

app = QApplication.instance() or QApplication([])
QSettings("ANU-Ellwood", "USB4000-Absorbance").clear()
seen = []
QMessageBox.information = staticmethod(lambda *a, **k: seen.append(("info", a[1])) or 0)
QMessageBox.warning = staticmethod(lambda *a, **k: 0)
QMessageBox.question = staticmethod(
    lambda *a, **k: seen.append(("question", a[1])) or QMessageBox.Yes)

# the opening prompt is a constructed QMessageBox, so intercept exec()
answers = {"value": QMessageBox.Ok}
def fake_exec(self):
    seen.append(("box", self.windowTitle()))
    return answers["value"]
QMessageBox.exec = fake_exec

w = gui.MainWindow(simulate=True); w.show(); pump(app, 0.3)
w.connect_device(); w.sp_avg.setValue(1); w.push_settings(); pump(app, 0.3)

# ---- 1. Cancel at the opening prompt: nothing should run ----
answers["value"] = QMessageBox.Cancel
w.rb_sim_dark.setChecked(True); pump(app, 0.2)
w.log_view.clear(); seen.clear()
w.on_auto_exposure(); pump(app, 2.0)
log = w.log_view.toPlainText()
print("1. Cancel ->", [t for t, _ in seen], "|",
      [l.split('] ',1)[-1] for l in log.splitlines()][:2])
assert seen and seen[0][0] == "box", seen
assert "cancelled" in log.lower()
assert "ms -> peak" not in log, "must not probe after Cancel"

# ---- 2. OK with the lamp off: runs, reports too dim, mentions lamp off ----
answers["value"] = QMessageBox.Ok
w.log_view.clear(); seen.clear()
w.on_auto_exposure(); pump(app, 20.0)
log = w.log_view.toPlainText()
assert "If the lamp was off, that is the reason" in log, log
print("2. lamp off ->", [l.split('] ',1)[-1] for l in log.splitlines()
                         if "too dim" in l][0][:95], "...")
assert not any(t == "question" for t, _ in seen), "no dark prompt on failure"

# ---- 3. OK with light: settles, then offers the dark ----
w.rb_sim_blank.setChecked(True); pump(app, 0.2)
w.sp_exposure.setValue(8.0); w.push_settings(); pump(app, 0.3)
w.log_view.clear(); seen.clear()
w.on_auto_exposure(); pump(app, 25.0)
kinds = [t for t, _ in seen]
print("3. with light -> dialogs:", kinds)
assert kinds[0] == "box" and "question" in kinds and "info" in kinds, kinds
assert w._dark is not None
print("   settled:", [l.split('] ',1)[-1] for l in
                      w.log_view.toPlainText().splitlines()
                      if "settled" in l])

# ---- 4. "Don't show this again" is honoured ----
box_count_before = sum(1 for t, _ in seen if t == "box")
w._settings.setValue("prompts/skip_lamp_check", True)
seen.clear()
w.on_auto_exposure(); pump(app, 20.0)
assert not any(t == "box" for t, _ in seen), "opening prompt should be skipped"
print("4. 'Don't show again' honoured: no opening prompt")

w._settings.clear()
w.close(); pump(app, 0.4)
print("\nPROMPT TEST PASSED")
