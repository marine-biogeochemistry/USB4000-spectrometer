import os, sys, time, tempfile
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
QMessageBox.exec = lambda self: 0
QMessageBox.information = staticmethod(lambda *a, **k: 0)

w = gui.MainWindow(simulate=True)
w.resize(1460, 840)
w.show()
pump(app, 0.5)
w.connect_device()
w.sp_avg.setValue(1)
w.push_settings()
pump(app, 0.3)
w.sp_exposure.setValue(100.0)
w.push_settings()
pump(app, 0.3)
for kind, rb in (("dark", w.rb_sim_dark), ("reference", w.rb_sim_blank),
                 ("sample", w.rb_sim_sample)):
    rb.setChecked(True); pump(app, 0.2)
    w.on_grab(kind); pump(app, 1.5)
w.chk_spec_xauto.setChecked(False)
w.sp_spec_xlo.setValue(380.0); w.sp_spec_xhi.setValue(760.0)
pump(app, 0.8)
w.grab().save(os.path.join(tempfile.gettempdir(), "abs_gui_restyled.png"))
print("saved; absorbance finite:", int(np.isfinite(w._absorbance).sum()))
print("ratio:", w.lbl_ratio.text())
w.close(); pump(app, 0.4)
