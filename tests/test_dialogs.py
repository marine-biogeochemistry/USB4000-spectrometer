import os, sys, time, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
from PySide6.QtWidgets import QApplication, QMessageBox
import USB4000_abs_gui as gui

def pump(app, s):
    end = time.time() + s
    while time.time() < end:
        app.processEvents(); time.sleep(0.005)

app = QApplication.instance() or QApplication([])
QMessageBox.exec = lambda self: 0
QMessageBox.information = staticmethod(lambda *a, **k: 0)

text, path = gui.help_text()
print("help source :", path)
print("help length :", len(text), "chars,", text.count("\n"), "lines")
assert path and "SINGLE-BEAM ABSORBANCE" in text

w = gui.MainWindow(simulate=True)
w.show(); pump(app, 0.4)
w.connect_device(); pump(app, 0.5)

menus = [w.menuBar().actions()[i].text() for i in range(len(w.menuBar().actions()))]
print("menus       :", menus)
assert menus == ["&File", "&View", "&Help"], menus
print("exit button :", w.btn_exit.text(), "| help button:", w.btn_help.text())

d = gui.HelpDialog(w); d.resize(900, 640); d.show(); pump(app, 0.5)
d.grab().save(os.path.join(tempfile.gettempdir(), "dlg_help.png")); d.close()

a = gui.AboutDialog(w, device="USB4000 (USB4J01152), 3840 px", backend="pyseabreeze")
a.show(); pump(app, 0.5)
a.grab().save(os.path.join(tempfile.gettempdir(), "dlg_about.png")); a.close()
print("dialogs rendered")

# the Exit button must shut the device down, not just hide the window
w.btn_exit.click(); pump(app, 0.8)
print("after Exit  : spec =", w._spec, "| visible =", w.isVisible())
assert w._spec is None and not w.isVisible()
print("\nDIALOG TEST PASSED")
