# qt_compat.py
try:
    from PyQt6 import QtWidgets, QtCore, QtGui
    Signal = QtCore.pyqtSignal
except ImportError:
    from PySide6 import QtWidgets, QtCore, QtGui
    Signal = QtCore.Signal

import pyqtgraph as pg
import pyqtgraph.opengl as gl

pg.setConfigOptions(antialias=True)