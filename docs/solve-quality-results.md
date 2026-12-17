# DC mesh and solver trials

These measurements separate changes to the solver from the time spent reading designs, building geometry and packaging results. See [DC solve performance](solve-performance.md) for full solve timings and usage.

Each row uses the same prebuilt problem for its board. One initial solve primed the process, worker pool and MKL. Each measured solve rebuilt the mesh, matrix, factors and adjoints. Mesh and total seconds are separate medians of three runs. Total includes meshing. Mesh times come from logs rounded to 0.01 seconds. The controls use the first native triangle kernels, before any later revisions to sparse assembly.

All differences below are maximum absolute changes from Accurate, the 0.3 mm reference with the full seed pattern. It is a numerical reference. Physical boards can differ. The reference has 20° minimum angle, eight seeds per point-injection ring at a 0.025 mm radius, 0.1 mm outline spacing, a grading ratio of 1.4, up to five rings and a width factor of five. Percentages compare against each baseline value. A missing applicable measurement is shown as n/a.

| Column | Definition |
|---|---|
| N | Unknowns after contracting equipotential patches |
| Drop | Supply-side drop for loads with at least 0.1 mV reference drop |
| Load and return | Load voltage and return-side drop, in mV |
| Loss | Total copper loss per rail |
| Via | Maximum via current per rail, in percent for reference currents at least 10 mA, otherwise mA |
| Peak J | Local peak current density per rail. Treat hotspot estimates with caution. |
| Changes | Load or rail verdicts that changed |

Only the first three rows are selectable quality modes. Other rows vary one Standard setting at a time, except for the final coarse trial. That trial combined a 1.2 mm maximum, width factor two and an 18° minimum angle with adjoints disabled. Omitting adjoints removes Copper ROI. The ordering test changes the zero-based PARDISO parameter `iparm[1]` from the observed value 3 to 2.

## KiCad Sandbox

| Trial | N | Mesh s | Total s | Drop % | Load mV | Return mV | Loss % | Via % | Via mA | Peak J % | Changes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Accurate, 0.3 mm | 14,684 | 0.03 | 0.066 | 0 | 0 | 0 | 0 | 0 | n/a | 0 | 0 |
| Standard, 0.6 mm | 5,059 | 0.02 | 0.029 | 0.011 | 0.002 | 0.002 | 0.204 | 1.1e-12 | n/a | 14.775 | 0 |
| Draft, 1.2 / 0.6 mm | 1,672 | 0.00 | 0.020 | 0.036 | 0.006 | 0.006 | 0.681 | 3.6e-09 | n/a | 57.004 | 0 |
| Size 0.9 mm | 3,242 | 0.02 | 0.026 | 0.023 | 0.004 | 0.004 | 0.438 | 1.2e-12 | n/a | 14.827 | 0 |
| Size 1.2 mm | 2,606 | 0.00 | 0.022 | 0.036 | 0.006 | 0.006 | 0.681 | 4.5e-12 | n/a | 9.195 | 0 |
| Angle 18° | 4,987 | 0.02 | 0.031 | 0.014 | 0.002 | 0.002 | 0.220 | 7.2e-10 | n/a | 42.586 | 0 |
| Angle 15° | 5,008 | 0.02 | 0.029 | 0.014 | 0.002 | 0.002 | 0.224 | 1.2e-09 | n/a | 55.345 | 0 |
| Angle 10° | 4,988 | 0.02 | 0.027 | 0.014 | 0.002 | 0.002 | 0.222 | 5.6e-10 | n/a | 55.251 | 0 |
| Injection ring, 4 seeds | 5,059 | 0.01 | 0.030 | 0.011 | 0.002 | 0.002 | 0.204 | 1.1e-12 | n/a | 14.775 | 0 |
| Injection radius 0.05 mm | 5,059 | 0.00 | 0.030 | 0.011 | 0.002 | 0.002 | 0.204 | 1.1e-12 | n/a | 14.775 | 0 |
| Seed spacing 0.2 mm | 5,053 | 0.00 | 0.027 | 0.120 | 0.021 | 0.001 | 0.134 | 5.8e-09 | n/a | 51.305 | 0 |
| No pad grading | 5,057 | 0.02 | 0.027 | 0.011 | 0.002 | 0.002 | 0.204 | 1.1e-11 | n/a | 9.225 | 0 |
| No via grading | 4,895 | 0.00 | 0.027 | 0.076 | 0.013 | 0.013 | 1.432 | 1.4e-08 | n/a | 14.827 | 0 |
| Grading ratio 1.8 | 4,923 | 0.02 | 0.028 | 0.052 | 0.009 | 0.009 | 0.984 | 1e-08 | n/a | 83.767 | 0 |
| At most 2 grading rings | 4,962 | 0.02 | 0.026 | 0.040 | 0.007 | 0.007 | 0.754 | 2.4e-09 | n/a | 83.762 | 0 |
| Width factor 3 | 4,125 | 0.02 | 0.027 | 0.011 | 0.002 | 0.002 | 0.204 | 3.6e-09 | n/a | 57.004 | 0 |
| Width factor 2 | 3,861 | 0.00 | 0.025 | 0.011 | 0.002 | 0.002 | 0.204 | 3.6e-09 | n/a | 14.827 | 0 |
| Adaptive, 3× maximum | 3,671 | 0.02 | 0.028 | 0.015 | 0.003 | 0.003 | 0.277 | 8e-10 | n/a | 70.734 | 0 |
| Omit adjoints | 5,059 | 0.00 | 0.026 | 0.011 | 0.002 | 0.002 | 0.204 | 1.1e-12 | n/a | 14.775 | 0 |
| PARDISO ordering 2 | 5,059 | 0.00 | 0.032 | 0.011 | 0.002 | 0.002 | 0.204 | 1.1e-12 | n/a | 14.775 | 0 |
| Coarse trial without adjoints | 1,388 | 0.02 | 0.018 | 0.041 | 0.007 | 0.007 | 0.737 | 6e-10 | n/a | 14.827 | 0 |

## Sandbox

| Trial | N | Mesh s | Total s | Drop % | Load mV | Return mV | Loss % | Via % | Via mA | Peak J % | Changes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Accurate, 0.3 mm | 1,926,807 | 1.66 | 10.386 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 |
| Standard, 0.6 mm | 519,990 | 0.42 | 2.678 | 0.270 | 0.007 | 0.003 | 0.458 | 3.2e-08 | 0.102 | 29.142 | 0 |
| Draft, 1.2 / 0.6 mm | 153,071 | 0.17 | 0.821 | 0.280 | 0.034 | 0.007 | 0.910 | 7.6e-08 | 0.078 | 46.565 | 0 |
| Size 0.9 mm | 259,734 | 0.20 | 1.308 | 0.474 | 0.012 | 0.005 | 0.805 | 3e-08 | 0.100 | 41.272 | 0 |
| Size 1.2 mm | 169,377 | 0.16 | 0.861 | 0.685 | 0.018 | 0.007 | 1.175 | 2.4e-08 | 0.078 | 46.565 | 0 |
| Angle 18° | 519,010 | 0.39 | 2.640 | 0.303 | 0.008 | 0.003 | 0.514 | 2.2e-08 | 0.007 | 29.447 | 0 |
| Angle 15° | 517,694 | 0.41 | 2.641 | 0.334 | 0.012 | 0.004 | 0.569 | 5.3e-08 | 0.035 | 29.845 | 0 |
| Angle 10° | 516,247 | 0.41 | 2.633 | 0.362 | 0.022 | 0.006 | 0.732 | 8.6e-09 | 0.079 | 32.700 | 0 |
| Injection ring, 4 seeds | 519,990 | 0.39 | 2.648 | 0.270 | 0.007 | 0.003 | 0.458 | 3.2e-08 | 0.102 | 29.142 | 0 |
| Injection radius 0.05 mm | 519,990 | 0.38 | 2.615 | 0.270 | 0.007 | 0.003 | 0.458 | 3.2e-08 | 0.102 | 29.142 | 0 |
| Seed spacing 0.2 mm | 519,365 | 0.36 | 2.619 | 0.381 | 0.017 | 0.003 | 0.622 | 1.8e-08 | 0.025 | 29.203 | 0 |
| No pad grading | 518,950 | 0.39 | 2.639 | 0.499 | 0.019 | 0.003 | 0.825 | 1.2e-08 | 0.102 | 29.142 | 0 |
| No via grading | 514,561 | 0.39 | 2.638 | 2.037 | 0.053 | 0.014 | 3.547 | 4.2e-08 | 0.149 | 35.411 | 0 |
| Grading ratio 1.8 | 515,476 | 0.38 | 2.637 | 0.758 | 0.020 | 0.005 | 1.285 | 8.6e-08 | 0.048 | 15.563 | 0 |
| At most 2 grading rings | 516,998 | 0.36 | 2.615 | 0.773 | 0.020 | 0.006 | 1.319 | 4.9e-08 | 0.152 | 29.251 | 0 |
| Width factor 3 | 502,145 | 0.36 | 2.550 | 0.270 | 0.031 | 0.003 | 0.458 | 7.8e-08 | 0.102 | 29.142 | 0 |
| Width factor 2 | 497,338 | 0.39 | 2.621 | 0.270 | 0.067 | 0.003 | 0.458 | 7.6e-08 | 0.102 | 29.142 | 0 |
| Adaptive, 3× maximum | 150,101 | 0.58 | 1.194 | 0.275 | 0.010 | 0.004 | 0.472 | 3.9e-08 | 0.095 | 47.583 | 0 |
| Omit adjoints | 519,990 | 0.45 | 1.920 | 0.270 | 0.007 | 0.003 | 0.458 | 3.2e-08 | 0.102 | 29.142 | 0 |
| PARDISO ordering 2 | 519,990 | 0.38 | 3.650 | 0.270 | 0.007 | 0.003 | 0.458 | 3.2e-08 | 0.102 | 29.142 | 0 |
| Coarse trial without adjoints | 144,906 | 0.16 | 0.525 | 0.816 | 0.085 | 0.007 | 1.392 | 4.3e-08 | 0.030 | 46.560 | 0 |

## Board A

| Trial | N | Mesh s | Total s | Drop % | Load mV | Return mV | Loss % | Via % | Via mA | Peak J % | Changes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Accurate, 0.3 mm | 482,805 | 0.53 | 2.238 | 0 | 0 | 0 | 0 | 0 | n/a | 0 | 0 |
| Standard, 0.6 mm | 422,322 | 0.48 | 2.039 | 0.079 | 0.021 | 0 | 0.135 | 0.00067 | n/a | 0.003 | 0 |
| Draft, 1.2 / 0.6 mm | 286,978 | 0.42 | 1.407 | 0.178 | 0.048 | 0 | 0.306 | 0.00074 | n/a | 10.600 | 0 |
| Size 0.9 mm | 412,455 | 0.44 | 1.892 | 0.134 | 0.036 | 0 | 0.228 | 0.00073 | n/a | 0.011 | 0 |
| Size 1.2 mm | 404,660 | 0.44 | 1.807 | 0.174 | 0.046 | 0 | 0.298 | 0.00086 | n/a | 0.023 | 0 |
| Angle 18° | 415,925 | 0.47 | 1.864 | 0.128 | 0.035 | 0 | 0.215 | 0.002 | n/a | 8.890 | 0 |
| Angle 15° | 411,971 | 0.53 | 1.934 | 0.248 | 0.067 | 0 | 0.407 | 0.051 | n/a | 2.913 | 0 |
| Angle 10° | 407,562 | 0.48 | 1.877 | 0.353 | 0.095 | 0 | 0.590 | 0.056 | n/a | 7.709 | 0 |
| Injection ring, 4 seeds | 422,193 | 0.45 | 1.869 | 0.365 | 0.099 | 0 | 0.614 | 0.070 | n/a | 19.096 | 0 |
| Injection radius 0.05 mm | 422,231 | 0.50 | 1.957 | 0.538 | 0.145 | 0 | 0.827 | 0.013 | n/a | 19.050 | 0 |
| Seed spacing 0.2 mm | 422,322 | 0.56 | 2.045 | 0.079 | 0.021 | 0 | 0.135 | 0.00067 | n/a | 0.003 | 0 |
| No pad grading | 422,322 | 0.52 | 1.970 | 0.079 | 0.021 | 0 | 0.135 | 0.00067 | n/a | 0.003 | 0 |
| No via grading | 378,049 | 0.26 | 1.574 | 0.678 | 0.183 | 0 | 1.131 | 0.197 | n/a | 10.989 | 0 |
| Grading ratio 1.8 | 399,700 | 0.38 | 1.744 | 0.356 | 0.096 | 0 | 0.579 | 0.187 | n/a | 10.036 | 0 |
| At most 2 grading rings | 403,422 | 0.36 | 1.773 | 0.211 | 0.057 | 0 | 0.353 | 0.009 | n/a | 10.218 | 0 |
| Width factor 3 | 299,601 | 0.44 | 1.444 | 0.092 | 0.025 | 0 | 0.156 | 0.00052 | n/a | 10.644 | 0 |
| Width factor 2 | 294,094 | 0.42 | 1.425 | 0.092 | 0.025 | 0 | 0.156 | 0.00053 | n/a | 10.685 | 0 |
| Adaptive, 3× maximum | 416,268 | 0.69 | 2.113 | 0.085 | 0.023 | 0 | 0.144 | 0.00071 | n/a | 0.095 | 0 |
| Omit adjoints | 422,322 | 0.44 | 1.536 | 0.079 | 0.021 | 0 | 0.135 | 0.00067 | n/a | 0.003 | 0 |
| PARDISO ordering 2 | 422,322 | 0.41 | 2.288 | 0.079 | 0.021 | 0 | 0.135 | 0.00067 | n/a | 0.003 | 0 |
| Coarse trial without adjoints | 276,872 | 0.44 | 1.137 | 0.270 | 0.073 | 0 | 0.459 | 0.005 | n/a | 10.687 | 0 |

## Board B

| Trial | N | Mesh s | Total s | Drop % | Load mV | Return mV | Loss % | Via % | Via mA | Peak J % | Changes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Accurate, 0.3 mm | 1,200,135 | 0.88 | 5.600 | 0 | 0 | 0 | 0 | 0 | n/a | 0 | 0 |
| Standard, 0.6 mm | 747,078 | 0.78 | 3.619 | 0.314 | 0.169 | 0.157 | 0.791 | 0.819 | n/a | 70.093 | 0 |
| Draft, 1.2 / 0.6 mm | 575,813 | 0.72 | 3.011 | 0.571 | 0.307 | 0.288 | 0.734 | 1.025 | n/a | 92.725 | 0 |
| Size 0.9 mm | 673,241 | 0.67 | 3.251 | 0.452 | 0.243 | 0.227 | 0.780 | 0.842 | n/a | 80.055 | 0 |
| Size 1.2 mm | 650,188 | 0.66 | 3.118 | 0.553 | 0.297 | 0.278 | 0.773 | 0.850 | n/a | 84.550 | 0 |
| Angle 18° | 726,174 | 0.69 | 3.481 | 0.870 | 0.468 | 0.444 | 0.968 | 0.886 | n/a | 69.909 | 0 |
| Angle 15° | 708,314 | 0.69 | 3.366 | 1.357 | 0.730 | 0.675 | 0.875 | 1.026 | n/a | 71.277 | 0 |
| Angle 10° | 690,343 | 0.75 | 3.417 | 3.046 | 1.639 | 1.552 | 1.289 | 1.509 | n/a | 71.663 | 0 |
| Injection ring, 4 seeds | 747,015 | 0.76 | 3.588 | 0.314 | 0.169 | 0.157 | 0.743 | 0.819 | n/a | 70.093 | 0 |
| Injection radius 0.05 mm | 747,064 | 0.70 | 3.612 | 0.314 | 0.169 | 0.157 | 0.743 | 0.814 | n/a | 70.093 | 0 |
| Seed spacing 0.2 mm | 743,978 | 0.67 | 3.588 | 0.841 | 0.453 | 0.442 | 0.627 | 0.816 | n/a | 69.268 | 0 |
| No pad grading | 746,965 | 0.80 | 3.702 | 0.314 | 0.169 | 0.157 | 0.791 | 0.819 | n/a | 70.093 | 0 |
| No via grading | 480,360 | 0.36 | 2.355 | 12.059 | 6.414 | 6.452 | 21.626 | 21.573 | n/a | 37.694 | 0 |
| Grading ratio 1.8 | 577,746 | 0.52 | 2.910 | 7.142 | 3.842 | 3.861 | 10.373 | 10.750 | n/a | 67.554 | 0 |
| At most 2 grading rings | 657,510 | 0.52 | 3.167 | 2.313 | 1.008 | 1.025 | 4.627 | 4.799 | n/a | 76.961 | 0 |
| Width factor 3 | 671,257 | 0.69 | 3.289 | 0.336 | 0.181 | 0.168 | 0.733 | 1.023 | n/a | 70.917 | 0 |
| Width factor 2 | 668,791 | 0.69 | 3.254 | 0.347 | 0.187 | 0.173 | 0.733 | 1.050 | n/a | 71.113 | 0 |
| Adaptive, 3× maximum | 720,217 | 1.25 | 3.989 | 0.321 | 0.173 | 0.160 | 0.788 | 0.832 | n/a | 73.402 | 0 |
| Omit adjoints | 747,078 | 0.75 | 2.984 | 0.314 | 0.169 | 0.157 | 0.791 | 0.819 | n/a | 70.093 | 0 |
| PARDISO ordering 2 | 747,078 | 0.73 | 4.637 | 0.314 | 0.169 | 0.157 | 0.791 | 0.819 | n/a | 70.093 | 0 |
| Coarse trial without adjoints | 550,877 | 0.70 | 2.256 | 1.198 | 0.644 | 0.608 | 0.898 | 1.288 | n/a | 104.4 | 0 |

## Board C

| Trial | N | Mesh s | Total s | Drop % | Load mV | Return mV | Loss % | Via % | Via mA | Peak J % | Changes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Accurate, 0.3 mm | 302,187 | 0.33 | 1.536 | 0 | 0 | 0 | 0 | 0 | n/a | 0 | 0 |
| Standard, 0.6 mm | 252,440 | 0.33 | 1.345 | 0.175 | 0.064 | 0 | 0.215 | 0.033 | n/a | 0.033 | 0 |
| Draft, 1.2 / 0.6 mm | 175,806 | 0.31 | 1.017 | 0.429 | 0.151 | 0 | 0.526 | 0.007 | n/a | 4.015 | 0 |
| Size 0.9 mm | 245,960 | 0.31 | 1.293 | 0.289 | 0.105 | 0 | 0.357 | 0.078 | n/a | 0.078 | 0 |
| Size 1.2 mm | 244,309 | 0.30 | 1.217 | 0.385 | 0.138 | 0 | 0.476 | 0.067 | n/a | 0.067 | 0 |
| Angle 18° | 247,116 | 0.31 | 1.304 | 0.303 | 0.111 | 0 | 0.365 | 0.188 | n/a | 0.794 | 0 |
| Angle 15° | 240,399 | 0.27 | 1.168 | 0.487 | 0.179 | 0 | 0.573 | 0.167 | n/a | 1.257 | 0 |
| Angle 10° | 231,871 | 0.30 | 1.228 | 0.776 | 0.286 | 0 | 0.897 | 0.133 | n/a | 1.349 | 0 |
| Injection ring, 4 seeds | 252,433 | 0.31 | 1.258 | 0.231 | 0.082 | 0 | 0.283 | 0.036 | n/a | 0.036 | 0 |
| Injection radius 0.05 mm | 252,445 | 0.27 | 1.226 | 0.311 | 0.107 | 0 | 0.356 | 0.121 | n/a | 0.121 | 0 |
| Seed spacing 0.2 mm | 252,440 | 0.30 | 1.245 | 0.175 | 0.064 | 0 | 0.215 | 0.033 | n/a | 0.033 | 0 |
| No pad grading | 252,440 | 0.28 | 1.247 | 0.175 | 0.064 | 0 | 0.215 | 0.033 | n/a | 0.033 | 0 |
| No via grading | 230,917 | 0.20 | 1.075 | 0.661 | 0.217 | 0 | 0.775 | 0.554 | n/a | 0.896 | 0 |
| Grading ratio 1.8 | 231,676 | 0.25 | 1.118 | 0.283 | 0.100 | 0 | 0.346 | 0.157 | n/a | 0.722 | 0 |
| At most 2 grading rings | 248,445 | 0.25 | 1.215 | 0.234 | 0.083 | 0 | 0.282 | 0.098 | n/a | 0.284 | 0 |
| Width factor 3 | 183,937 | 0.27 | 0.951 | 0.216 | 0.077 | 0 | 0.266 | 0.027 | n/a | 4.037 | 0 |
| Width factor 2 | 181,371 | 0.30 | 1.028 | 0.239 | 0.084 | 0 | 0.292 | 0.074 | n/a | 5.161 | 0 |
| Adaptive, 3× maximum | 252,075 | 0.67 | 1.620 | 0.173 | 0.064 | 0 | 0.214 | 0.028 | n/a | 0.033 | 0 |
| Omit adjoints | 252,440 | 0.27 | 1.029 | 0.175 | 0.064 | 0 | 0.215 | 0.033 | n/a | 0.033 | 0 |
| PARDISO ordering 2 | 252,440 | 0.28 | 1.516 | 0.175 | 0.064 | 0 | 0.215 | 0.033 | n/a | 0.033 | 0 |
| Coarse trial without adjoints | 167,025 | 0.26 | 0.764 | 0.595 | 0.216 | 0 | 0.737 | 0.066 | n/a | 6.185 | 0 |

## Board D

| Trial | N | Mesh s | Total s | Drop % | Load mV | Return mV | Loss % | Via % | Via mA | Peak J % | Changes |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Accurate, 0.3 mm | 15,175 | 0.05 | 0.344 | 0 | 0 | 0 | 0 | n/a | n/a | 0 | 0 |
| Standard, 0.6 mm | 11,598 | 0.05 | 0.318 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Draft, 1.2 / 0.6 mm | 7,548 | 0.05 | 0.317 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Size 0.9 mm | 11,041 | 0.05 | 0.366 | 1.345 | 0.266 | 0 | 1.345 | n/a | n/a | 0.813 | 0 |
| Size 1.2 mm | 11,008 | 0.05 | 0.324 | 1.436 | 0.284 | 0 | 1.437 | n/a | n/a | 0.939 | 0 |
| Angle 18° | 11,474 | 0.05 | 0.335 | 0.940 | 0.186 | 0 | 0.940 | n/a | n/a | 3.244 | 0 |
| Angle 15° | 11,405 | 0.05 | 0.333 | 0.957 | 0.189 | 0 | 0.957 | n/a | n/a | 1.481 | 0 |
| Angle 10° | 11,210 | 0.05 | 0.382 | 1.049 | 0.207 | 0 | 1.049 | n/a | n/a | 0.850 | 0 |
| Injection ring, 4 seeds | 11,598 | 0.05 | 0.348 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Injection radius 0.05 mm | 11,598 | 0.05 | 0.341 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Seed spacing 0.2 mm | 11,768 | 0.05 | 0.331 | 0.927 | 0.183 | 0 | 0.927 | n/a | n/a | 1.841 | 0 |
| No pad grading | 11,280 | 0.05 | 0.357 | 1.148 | 0.227 | 0 | 1.149 | n/a | n/a | 2.263 | 0 |
| No via grading | 10,962 | 0.05 | 0.356 | 0.899 | 0.178 | 0 | 0.899 | n/a | n/a | 2.634 | 0 |
| Grading ratio 1.8 | 10,765 | 0.05 | 0.347 | 0.927 | 0.183 | 0 | 0.928 | n/a | n/a | 5.440 | 0 |
| At most 2 grading rings | 11,546 | 0.05 | 0.335 | 1.041 | 0.206 | 0 | 1.041 | n/a | n/a | 2.990 | 0 |
| Width factor 3 | 7,548 | 0.06 | 0.374 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Width factor 2 | 7,488 | 0.05 | 0.342 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Adaptive, 3× maximum | 11,538 | 0.08 | 0.369 | 0.941 | 0.186 | 0 | 0.941 | n/a | n/a | 2.916 | 0 |
| Omit adjoints | 11,598 | 0.05 | 0.365 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| PARDISO ordering 2 | 11,598 | 0.05 | 0.339 | 0.895 | 0.177 | 0 | 0.896 | n/a | n/a | 2.557 | 0 |
| Coarse trial without adjoints | 6,426 | 0.05 | 0.345 | 1.701 | 0.336 | 0 | 1.702 | n/a | n/a | 2.197 | 0 |
