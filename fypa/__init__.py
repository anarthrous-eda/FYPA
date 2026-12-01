"""FYPA - FEM Y-parameter Power Analyser.

DC power-delivery-network analysis for Altium PCB designs. The command-line
entry point is :func:`fypa.cli.main`, invoked via the ``FYPA.py`` launcher
shim at the repository root.
"""
import os as _os

# Four OpenBLAS threads (numpy and scipy's dense linear algebra) unless the
# user sets otherwise. OpenBLAS's default (one thread per logical core)
# spends far longer coordinating than working on small matrices - 64 solves
# of 111 x 111 took 8.8 s with the default, 0.1 s with four - and on this
# class of machine was slower on large ones too (a 1500 x 1500 complex
# solve: 1.8 s default, 0.08 s with four). DC and AC results were checked
# to be the same (to 1e-14) on every example board. MKL, which PARDISO's
# FEM solve uses, is left alone. Set before numpy is first imported, which
# importing this package does not do.
_os.environ.setdefault("OPENBLAS_NUM_THREADS", "4")

