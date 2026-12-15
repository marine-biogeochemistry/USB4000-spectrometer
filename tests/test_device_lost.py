import os, sys, time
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
seen = []
QMessageBox.warning = staticmethod(lambda *a, **k: seen.append(a[2]) or 0)
QMessageBox.information = staticmethod(lambda *a, **k: 0)
QMessageBox.exec = lambda self: 0

w = gui.MainWindow(simulate=True); w.show(); pump(app, 0.3)
w.connect_device(); pump(app, 0.4)
assert w._spec is not None and w.btn_connect.text() == "Disconnect"
print("connected:", w.lbl_device.text()[:40])

w.on_worker_error("read timed out ([Errno 10060] Operation timed out). "
                  "The spectrometer did not return a spectrum in time")
pump(app, 1.0)
print("after timeout -> spec:", w._spec, "| button:", w.btn_connect.text())
assert w._spec is None, "device should have been released"
assert w.btn_connect.text() == "Connect"
assert "released" in seen[-1], seen[-1]
print("dialog said:", seen[-1].splitlines()[-1][:70], "...")

# an ordinary error must NOT drop the connection
w.connect_device(); pump(app, 0.4)
w.on_worker_error("this device does not support the nonlinearity correction")
pump(app, 0.5)
assert w._spec is not None, "a harmless error should not disconnect"
print("harmless error kept the connection: ok")
w.close(); pump(app, 0.4)
print("\nLOST-DEVICE TEST PASSED")
