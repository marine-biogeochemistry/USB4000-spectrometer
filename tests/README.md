# Tests

Plain scripts, not pytest: each one builds the real GUI, drives it against the
simulated spectrometer in `usb4000.py`, and asserts on what it finds. No
hardware is needed and nothing is installed beyond the normal requirements.

They run offscreen (`QT_QPA_PLATFORM=offscreen` is set by each script), so
they work over SSH and in CI.

| Script | What it covers |
| --- | --- |
| `test_abs_gui.py` | Connect, grab dark/reference/sample, absorbance arithmetic, band averaging, the min-reference-signal threshold, saving and reloading a measurement, x-range clamping |
| `test_auto_exposure.py` | Auto exposure with light, starting over-exposed, and with the lamp blocked |
| `test_device_lost.py` | A read timeout releases the spectrometer; a harmless error does not |
| `test_prompts.py` | The lamp prompt before auto exposure, Cancel, the dark prompt after, and "don't show again" |
| `test_dialogs.py` | Help and About build and render; Exit shuts the device down |
| `test_monitor_gui.py` | The streaming GUI: frames, dark/reference, logging, file rollover, snapshots |

Run them one at a time:

```
python test_abs_gui.py
```

or all of them:

```
python run_all.py
```

Each prints what it checked and ends with `... PASSED`, or raises.

## Note on modal dialogs

The GUIs use modal dialogs (the lamp prompt, the dark prompt, warnings). A
test that does not stub them will hang rather than fail, so each script
replaces `QMessageBox.information`, `warning`, `question` and `exec` before
building the window. If you add a prompt, add a stub.
