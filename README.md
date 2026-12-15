# USB4000-spectrometer

PC software for the Ocean Optics USB4000 miniature spectrometer: a thin
driver layer over [python-seabreeze](https://github.com/ap--/python-seabreeze)
and two PySide6 programs built on it — one for single-beam absorbance, one for
watching and logging a live spectrum.

![The absorbance GUI](docs/images/abs_gui.png)

## What is here

| File | What it is |
| --- | --- |
| `usb4000.py` | Driver layer: open/close, wavelengths, integration time, `read()`, plus a simulated device with the same interface and a diagnostics report. Runs standalone as a connection check. |
| `USB4000_abs_gui.py` | Single-beam absorbance: dark / reference / sample, absorbance spectrum, band values, CSV per measurement. |
| `USB4000_monitor_gui.py` | Live streaming and logging: continuous plot, snapshots, CSV time series. |
| `make_abs_icon.py` | Generates `abs_icon.ico`. |
| `tests/` | Headless tests that run against the simulated spectrometer — no hardware needed. |

Both GUIs sit on the same `usb4000.py` and either runs on its own.

## Install

```
conda create -n marine_env python=3.12 -y
conda activate marine_env
conda install -c conda-forge libusb -y
pip install -r requirements.txt
```

`libusb` is the one that is easy to miss. It is not on PyPI, and the
`pyseabreeze` backend cannot claim a WinUSB device without it.

## Check the connection before anything else

```
python usb4000.py
```

This prints a diagnostics report — interpreter, package versions, which
seabreeze backend loaded, how many spectrometers each can see — then reads one
spectrum. With no hardware attached it falls back to the simulated device so
you can still see it work.

If it reports no spectrometer, the answer is almost certainly in
**[docs/windows-drivers.md](docs/windows-drivers.md)**. Read that before
changing anything: the usual cause is the device being bound to a driver
seabreeze cannot use, and the two backends differ in what they will accept.

## Running

```
python USB4000_abs_gui.py                 # absorbance
python USB4000_monitor_gui.py             # live streaming and logging
python USB4000_abs_gui.py --simulate      # no hardware needed
python USB4000_abs_gui.py --backend pyseabreeze
```

`--backend auto` is the default. It asks each backend what it can see before
committing to one, which matters because seabreeze fixes its backend the first
time it is used and cannot switch afterwards without a restart.

## Single-beam absorbance

Three measurements down the same light path, with the lamp and the cuvettes
moved by hand:

```
A = -log10( (sample - dark) / (reference - dark) )
```

1. **Auto Integration Time** with the lamp on and the blank in the beam. It
   solves the detector's straight line — counts are
   `pedestal + (dark current + photons) x time`, so two unsaturated exposures
   give both the slope and the intercept, and the intercept is the dark floor
   measured rather than guessed. Usually two or three exposures.
2. It then offers to take the **dark**, because a dark belongs to the
   integration time it was taken at and any earlier one is now stale.
3. **Grab reference**, then **Grab sample**.

Band 1, band 2 and a baseline are read as the mean over centre ± a half-width,
defaulting to mCP's 434 / 578 / 690 nm — editable, and tied to no particular
dye. There is no pH or alkalinity calculation here.

Full operating notes are in `USB4000_abs_help.txt`, which is also the in-program
help (Help button, Help menu, or F1).

## Saved files

One CSV per measurement: a `#` metadata header with the settings and band
values, then wavelength, the three raw spectra and the absorbance.

```python
import pandas as pd
df = pd.read_csv("sample_20261215_094512.csv", comment="#")
```

The monitor GUI's time-series logs use the same convention: four leading
columns then one column per wavelength, so

```python
df = pd.read_csv(path, comment="#")
wl = df.columns[4:].astype(float)
spectra = df.iloc[:, 4:].to_numpy()
```

A full 3840-pixel row is about 28 kB, so trim the wavelength range for long
runs.

## Windows executable

A prebuilt `USB4000_Abs.exe` is attached to the
[latest release](../../releases/latest). It needs no Python installed, but it
still needs the spectrometer bound to a driver it can use — see
[docs/windows-drivers.md](docs/windows-drivers.md).

Building your own is not covered here; run it from Python instead.

## Tests

```
cd tests
python test_abs_gui.py
python test_auto_exposure.py
python test_device_lost.py
python test_prompts.py
python test_dialogs.py
python test_monitor_gui.py
```

They drive the real GUIs headless against the simulated spectrometer, so they
need no instrument. See `tests/README.md`.

## Tested with

Python 3.12, seabreeze 2.11, PySide6 6.11, numpy 2.4, matplotlib, pyqtgraph
0.14, on Windows 11 with a USB4000 on the pyseabreeze backend.

## Credits

Conceived and directed by **Michael Ellwood**, Australian National University.
The code was written by Claude (Anthropic) to his design and direction.

Licensed under the MIT License — see [LICENSE](LICENSE).
