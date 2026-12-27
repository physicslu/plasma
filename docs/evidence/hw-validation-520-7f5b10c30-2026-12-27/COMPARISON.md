# Comparison of equal Batches

## Stage 1: Site 1, 20 Batches: 20 Batches against #1929

| Measure | n | #1929 mean | New mean | Change | New P50 | P95 | P99 | Min | Max | #1929 P95 | #1929 max |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time (s) | 20 | 38.47 | 35.30 | -8.2% | 30.64 | 54.25 | 55.23 | 12.62 | 55.23 | 55.94 | 57.51 |
| Job, Site 1 (ms) | 20 | 7,266 | 7,162 | -1.4% | 8,242 | 8,651 | 8,689 | 5,236 | 8,689 | 8,714 | 8,722 |
| Bundle upload step (s) | 14 | 10.98 | 6.09 | -44.5% | 5.23 | 11.34 | 11.34 | 5.18 | 11.34 | 12.54 | 12.54 |
| FPGA load (s) | 10 | 16.09 | 16.51 | +2.6% | 16.57 | 17.68 | 17.68 | 15.56 | 17.68 | 18.70 | 18.70 |
| STATUS during Batches (ms) | 145 | 24.3 | 24.9 | +2.2% | 23.4 | 36.0 | 44.6 | 18.2 | 141.0 | 38.2 | 79.4 |
| SD write I/Os per Batch | 20 | 502 | 327 | -34.8% | 266 | 626 | 710 | 58 | 710 | 830 | 908 |
| SD written per Batch (MiB) | 20 | 7.86 | 3.61 | -54.1% | 2.47 | 10.66 | 11.33 | 0.70 | 11.33 | 11.79 | 12.17 |
| SD time per write (ms) | 20 | 67.1 | 55.1 | -17.9% | 43.9 | 95.3 | 96.3 | 27.6 | 96.3 | 136.3 | 143.7 |
| SD read I/Os per Batch | 20 | BASELINE UNAVAILABLE | 83 | - | 37 | 239 | 294 | 4 | 294 | - | - |
| SD read per Batch (MiB) | 20 | BASELINE UNAVAILABLE | 4.68 | - | 2.91 | 13.73 | 14.82 | 0.02 | 14.82 | - | - |
| SD time per read (ms) | 20 | BASELINE UNAVAILABLE | 5.9 | - | 5.0 | 11.2 | 15.6 | 1.5 | 15.6 | - | - |
| Job state write (ms) | 20 | 48.1 | 49.8 | +3.4% | 37.2 | 96.4 | 143.7 | 33.6 | 143.7 | 133.5 | 136.5 |
| Z2 CPU (%) | 20 | 46.4 | 48.5 | +4.6% | 48.5 | 51.1 | 52.2 | 44.8 | 52.2 | 49.6 | 51.1 |
| Z2 RAM used (MiB) | 20 | 187.6 | 168.6 | -10.1% | 167.3 | 171.9 | 172.2 | 163.9 | 172.2 | 190.4 | 190.5 |
| Z2 RAM available, minimum (MiB) | 20 | 286 | 304 | +6.3% | 300 | 315 | 316 | 286 | 316 | 296 | 297 |
| Runtime RSS (MiB) | 20 | 22.4 | 21.1 | -5.7% | 21.2 | 21.4 | 21.4 | 19.6 | 21.4 | 22.7 | 23.5 |
| Controller CPU (%) | 20 | 1.34 | 1.16 | -13.7% | 1.12 | 1.39 | 1.40 | 1.07 | 1.40 | 1.48 | 2.04 |
| Controller RAM, whole host (MiB) | 20 | 7,500 | 7,574 | +1.0% | 7,568 | 7,604 | 7,621 | 7,556 | 7,621 | 7,509 | 7,550 |
| Manager RSS (MiB) | 20 | 144.3 | 116.2 | -19.5% | 119.5 | 119.6 | 119.6 | 85.1 | 119.6 | 151.7 | 151.7 |
| Production Log per Batch (KiB) | 19 | 20.8 | 19.5 | -5.9% | 20.0 | 20.0 | 20.0 | 18.6 | 20.0 | 21.2 | 21.2 |
| Permanent record per Batch (KiB) | 19 | BASELINE UNAVAILABLE | 4.6 | - | 4.6 | 4.6 | 4.6 | 4.5 | 4.6 | - | - |

| Batch type | n | #1929 mean (s) | New mean (s) | Change |
|---|---|---|---|---|
| same-bundle | 6 | 14.76 | 14.76 | -0.0% |
| reuse | 4 | 34.30 | 28.67 | -16.4% |
| switch | 10 | 54.36 | 50.27 | -7.5% |

Uploads: new 2 full, 12 reused; #1929 14 full, 0 reused. FPGA loads: new 10, #1929 10. STATUS failures during Batches: new 0, #1929 0.

## Stage 1: Site 1, 20 Batches: 20 Batches against #1953

| Measure | n | #1953 mean | New mean | Change | New P50 | P95 | P99 | Min | Max | #1953 P95 | #1953 max |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time (s) | 20 | 35.63 | 35.30 | -0.9% | 30.64 | 54.25 | 55.23 | 12.62 | 55.23 | 55.79 | 57.16 |
| Job, Site 1 (ms) | 20 | 7,224 | 7,162 | -0.9% | 8,242 | 8,651 | 8,689 | 5,236 | 8,689 | 8,661 | 8,669 |
| Bundle upload step (s) | 14 | 6.63 | 6.09 | -8.1% | 5.23 | 11.34 | 11.34 | 5.18 | 11.34 | 12.73 | 12.73 |
| FPGA load (s) | 10 | 16.10 | 16.51 | +2.5% | 16.57 | 17.68 | 17.68 | 15.56 | 17.68 | 16.67 | 16.67 |
| STATUS during Batches (ms) | 145 | 24.7 | 24.9 | +0.5% | 23.4 | 36.0 | 44.6 | 18.2 | 141.0 | 39.8 | 56.8 |
| SD write I/Os per Batch | 20 | 381 | 327 | -14.2% | 266 | 626 | 710 | 58 | 710 | 868 | 889 |
| SD written per Batch (MiB) | 20 | 4.25 | 3.61 | -15.1% | 2.47 | 10.66 | 11.33 | 0.70 | 11.33 | 12.17 | 12.24 |
| SD time per write (ms) | 20 | 51.3 | 55.1 | +7.5% | 43.9 | 95.3 | 96.3 | 27.6 | 96.3 | 119.3 | 129.1 |
| SD read I/Os per Batch | 20 | BASELINE UNAVAILABLE | 83 | - | 37 | 239 | 294 | 4 | 294 | - | - |
| SD read per Batch (MiB) | 20 | BASELINE UNAVAILABLE | 4.68 | - | 2.91 | 13.73 | 14.82 | 0.02 | 14.82 | - | - |
| SD time per read (ms) | 20 | BASELINE UNAVAILABLE | 5.9 | - | 5.0 | 11.2 | 15.6 | 1.5 | 15.6 | - | - |
| Job state write (ms) | 20 | 73.3 | 49.8 | -32.0% | 37.2 | 96.4 | 143.7 | 33.6 | 143.7 | 125.7 | 402.8 |
| Z2 CPU (%) | 20 | 47.9 | 48.5 | +1.2% | 48.5 | 51.1 | 52.2 | 44.8 | 52.2 | 49.9 | 50.8 |
| Z2 RAM used (MiB) | 20 | 186.2 | 168.6 | -9.4% | 167.3 | 171.9 | 172.2 | 163.9 | 172.2 | 190.9 | 191.0 |
| Z2 RAM available, minimum (MiB) | 20 | 287 | 304 | +5.9% | 300 | 315 | 316 | 286 | 316 | 297 | 306 |
| Runtime RSS (MiB) | 20 | 21.2 | 21.1 | -0.5% | 21.2 | 21.4 | 21.4 | 19.6 | 21.4 | 21.4 | 21.4 |
| Controller CPU (%) | 20 | 1.80 | 1.16 | -35.6% | 1.12 | 1.39 | 1.40 | 1.07 | 1.40 | 2.85 | 5.01 |
| Controller RAM, whole host (MiB) | 20 | 7,571 | 7,574 | +0.0% | 7,568 | 7,604 | 7,621 | 7,556 | 7,621 | 7,653 | 7,660 |
| Manager RSS (MiB) | 20 | 126.4 | 116.2 | -8.1% | 119.5 | 119.6 | 119.6 | 85.1 | 119.6 | 129.4 | 129.4 |
| Production Log per Batch (KiB) | 19 | 20.8 | 19.5 | -5.9% | 20.0 | 20.0 | 20.0 | 18.6 | 20.0 | 21.3 | 21.3 |
| Permanent record per Batch (KiB) | 19 | BASELINE UNAVAILABLE | 4.6 | - | 4.6 | 4.6 | 4.6 | 4.5 | 4.6 | - | - |

| Batch type | n | #1953 mean (s) | New mean (s) | Change |
|---|---|---|---|---|
| same-bundle | 6 | 14.49 | 14.76 | +1.8% |
| reuse | 4 | 29.17 | 28.67 | -1.7% |
| switch | 10 | 50.90 | 50.27 | -1.2% |

Uploads: new 2 full, 12 reused; #1953 3 full, 11 reused. FPGA loads: new 10, #1953 10. STATUS failures during Batches: new 0, #1953 0.

Growth in this stage, per 100 Batches (least squares); quarter means

| Measure | #1929 | New | New, by quarter |
|---|---|---|---|
| Total Batch Time (s) | -49.17 | -61.70 | 44.6, 27.8, 37.7, 31.1 |
| STATUS during Batches (ms) | -9.62 | +26.22 | 24.6, 23.0, 22.9, 29.2 |
| Z2 RAM used (MiB) | -22.89 | +2.85 | 168.6, 167.8, 169.5, 168.7 |
| Runtime RSS (MiB) | +4.23 | -4.32 | 21.2, 21.4, 21.1, 20.6 |
| Controller RAM, whole host (MiB) | -4.45 | -23.20 | 7577.6, 7568.2, 7575.3, 7573.3 |
| Manager RSS (MiB) | -25.41 | +89.30 | 106.2, 119.4, 119.5, 119.6 |

## Stage 2: Site 1, 100 Batches: 100 Batches against #1929

| Measure | n | #1929 mean | New mean | Change | New P50 | P95 | P99 | Min | Max | #1929 P95 | #1929 max |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time (s) | 100 | 38.78 | 35.60 | -8.2% | 36.52 | 51.38 | 54.19 | 12.18 | 54.81 | 55.33 | 56.78 |
| Job, Site 1 (ms) | 100 | 7,128 | 7,042 | -1.2% | 5,998 | 8,636 | 8,797 | 5,254 | 8,835 | 8,744 | 9,128 |
| Bundle upload step (s) | 76 | 10.13 | 5.55 | -45.2% | 5.24 | 9.20 | 11.34 | 5.19 | 11.34 | 11.74 | 12.75 |
| FPGA load (s) | 50 | 15.91 | 16.19 | +1.7% | 15.61 | 17.63 | 18.63 | 15.55 | 18.63 | 16.66 | 17.62 |
| STATUS during Batches (ms) | 720 | 25.2 | 24.7 | -1.8% | 24.1 | 32.4 | 48.2 | 18.4 | 98.7 | 35.1 | 55.7 |
| SD write I/Os per Batch | 100 | 522 | 333 | -36.2% | 315 | 548 | 690 | 25 | 722 | 822 | 1,021 |
| SD written per Batch (MiB) | 100 | 8.35 | 3.39 | -59.5% | 3.80 | 5.08 | 11.16 | 0.53 | 11.44 | 11.79 | 12.80 |
| SD time per write (ms) | 100 | 58.1 | 70.9 | +22.1% | 52.0 | 166.8 | 248.6 | 9.4 | 416.2 | 111.7 | 154.0 |
| SD read I/Os per Batch | 100 | BASELINE UNAVAILABLE | 65 | - | 38 | 187 | 201 | 0 | 245 | - | - |
| SD read per Batch (MiB) | 100 | BASELINE UNAVAILABLE | 4.29 | - | 3.22 | 12.64 | 13.58 | 0.00 | 14.04 | - | - |
| SD time per read (ms) | 99 | BASELINE UNAVAILABLE | 7.1 | - | 5.7 | 15.2 | 56.1 | 1.0 | 56.1 | - | - |
| Job state write (ms) | 100 | 52.2 | 77.8 | +49.1% | 38.4 | 251.3 | 769.2 | 33.5 | 1,250.8 | 138.0 | 419.9 |
| Z2 CPU (%) | 100 | 46.7 | 48.6 | +4.0% | 48.9 | 51.0 | 51.8 | 43.0 | 52.5 | 50.0 | 53.0 |
| Z2 RAM used (MiB) | 100 | 190.0 | 174.6 | -8.1% | 172.9 | 189.8 | 190.9 | 166.7 | 191.4 | 195.5 | 196.2 |
| Z2 RAM available, minimum (MiB) | 100 | 283 | 299 | +5.6% | 296 | 314 | 315 | 274 | 315 | 295 | 306 |
| Runtime RSS (MiB) | 100 | 25.3 | 22.2 | -12.1% | 22.1 | 24.6 | 24.8 | 19.8 | 24.9 | 27.3 | 27.4 |
| Controller CPU (%) | 100 | 1.30 | 1.12 | -13.2% | 1.11 | 1.23 | 1.30 | 1.05 | 1.34 | 1.52 | 2.15 |
| Controller RAM, whole host (MiB) | 100 | 7,489 | 7,574 | +1.1% | 7,573 | 7,588 | 7,611 | 7,556 | 7,621 | 7,510 | 7,530 |
| Manager RSS (MiB) | 100 | 143.0 | 123.6 | -13.5% | 124.6 | 125.5 | 125.5 | 119.6 | 125.5 | 151.7 | 152.1 |
| Production Log per Batch (KiB) | 99 | 20.8 | 19.6 | -5.9% | 20.0 | 20.0 | 20.0 | 18.6 | 20.0 | 21.2 | 21.2 |
| Permanent record per Batch (KiB) | 99 | BASELINE UNAVAILABLE | 4.6 | - | 4.6 | 4.6 | 4.6 | 4.5 | 4.6 | - | - |

| Batch type | n | #1929 mean (s) | New mean (s) | Change |
|---|---|---|---|---|
| same-bundle | 24 | 14.58 | 14.77 | +1.3% |
| reuse | 26 | 33.99 | 29.90 | -12.0% |
| switch | 50 | 52.89 | 48.56 | -8.2% |

Uploads: new 4 full, 72 reused; #1929 76 full, 0 reused. FPGA loads: new 50, #1929 50. STATUS failures during Batches: new 0, #1929 0.

Growth in this stage, per 100 Batches (least squares); quarter means

| Measure | #1929 | New | New, by quarter |
|---|---|---|---|
| Total Batch Time (s) | -1.25 | +1.00 | 34.0, 37.0, 36.4, 35.0 |
| STATUS during Batches (ms) | +1.48 | +0.08 | 24.4, 25.0, 24.9, 24.6 |
| Z2 RAM used (MiB) | +3.64 | +17.99 | 169.7, 171.4, 173.1, 184.0 |
| Runtime RSS (MiB) | +5.04 | +5.29 | 20.3, 21.5, 22.9, 24.3 |
| Controller RAM, whole host (MiB) | -15.87 | +0.13 | 7572.9, 7575.3, 7575.9, 7572.3 |
| Manager RSS (MiB) | +0.46 | +5.85 | 120.3, 124.5, 124.7, 125.2 |

## Stage 3: Sites 1 and 2: 400 Batches against #1929

| Measure | n | #1929 mean | New mean | Change | New P50 | P95 | P99 | Min | Max | #1929 P95 | #1929 max |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time (s) | 400 | 38.27 | 36.20 | -5.4% | 37.80 | 51.37 | 55.30 | 12.98 | 57.32 | 54.51 | 57.12 |
| Job, Site 1 (ms) | 400 | 7,733 | 7,660 | -0.9% | 7,414 | 9,325 | 9,572 | 5,696 | 10,614 | 9,438 | 9,916 |
| Job, Site 2 (ms) | 400 | 7,690 | 7,613 | -1.0% | 7,194 | 9,307 | 9,497 | 5,678 | 10,210 | 9,389 | 9,716 |
| Bundle upload step (s) | 300 | 8.65 | 5.57 | -35.5% | 5.26 | 9.27 | 11.60 | 5.19 | 12.29 | 9.80 | 11.58 |
| FPGA load (s) | 199 | 15.84 | 15.84 | +0.0% | 15.60 | 16.66 | 17.64 | 15.54 | 17.65 | 16.66 | 17.69 |
| STATUS during Batches (ms) | 2924 | 28.1 | 28.3 | +0.6% | 25.5 | 45.4 | 56.0 | 18.9 | 115.0 | 45.0 | 83.9 |
| SD write I/Os per Batch | 400 | 556 | 357 | -35.9% | 359 | 615 | 743 | 44 | 805 | 899 | 1,114 |
| SD written per Batch (MiB) | 400 | 8.93 | 3.83 | -57.1% | 4.18 | 5.88 | 11.79 | 0.93 | 12.24 | 12.65 | 17.65 |
| SD time per write (ms) | 400 | 39.5 | 57.9 | +46.6% | 43.4 | 136.3 | 199.3 | 9.0 | 285.0 | 79.5 | 156.2 |
| SD read I/Os per Batch | 400 | BASELINE UNAVAILABLE | 24 | - | 0 | 196 | 298 | 0 | 359 | - | - |
| SD read per Batch (MiB) | 400 | BASELINE UNAVAILABLE | 1.23 | - | 0.00 | 11.16 | 14.25 | 0.00 | 18.41 | - | - |
| SD time per read (ms) | 183 | BASELINE UNAVAILABLE | 5.6 | - | 3.5 | 11.3 | 16.9 | 1.0 | 231.0 | - | - |
| Job state write (ms) | 800 | 44.5 | 64.8 | +45.6% | 46.6 | 149.5 | 305.9 | 28.0 | 1,471.9 | 127.8 | 526.2 |
| Z2 CPU (%) | 400 | 57.9 | 58.9 | +1.8% | 57.2 | 68.3 | 70.0 | 51.1 | 70.8 | 69.2 | 70.8 |
| Z2 RAM used (MiB) | 400 | 189.5 | 186.0 | -1.8% | 186.9 | 191.4 | 192.1 | 172.1 | 193.4 | 195.8 | 197.2 |
| Z2 RAM available, minimum (MiB) | 400 | 284 | 288 | +1.6% | 292 | 308 | 308 | 274 | 309 | 304 | 306 |
| Runtime RSS (MiB) | 400 | 26.1 | 24.5 | -6.2% | 24.3 | 25.7 | 25.8 | 23.4 | 26.7 | 27.6 | 28.6 |
| Controller CPU (%) | 400 | 1.44 | 1.22 | -14.9% | 1.16 | 1.43 | 2.27 | 1.05 | 4.96 | 1.77 | 6.54 |
| Controller RAM, whole host (MiB) | 400 | 7,727 | 7,592 | -1.7% | 7,591 | 7,619 | 7,647 | 7,547 | 7,750 | 8,145 | 8,253 |
| Manager RSS (MiB) | 400 | 142.8 | 126.5 | -11.5% | 126.6 | 126.9 | 135.8 | 114.5 | 136.3 | 151.6 | 152.2 |
| Production Log per Batch (KiB) | 399 | 37.2 | 34.8 | -6.6% | 34.8 | 35.3 | 35.3 | 33.8 | 35.3 | 37.7 | 37.7 |
| Permanent record per Batch (KiB) | 399 | BASELINE UNAVAILABLE | 7.8 | - | 7.8 | 7.8 | 7.8 | 7.7 | 7.8 | - | - |

| Batch type | n | #1929 mean (s) | New mean (s) | Change |
|---|---|---|---|---|
| same-bundle | 100 | 15.44 | 15.66 | +1.5% |
| reuse | 101 | 33.54 | 30.67 | -8.6% |
| switch | 199 | 52.15 | 49.34 | -5.4% |

Uploads: new 17 full, 283 reused; #1929 300 full, 0 reused. FPGA loads: new 199, #1929 199. STATUS failures during Batches: new 0, #1929 0.

## Stage 3: Sites 1 and 2: 80 Batches against #1953

| Measure | n | #1953 mean | New mean | Change | New P50 | P95 | P99 | Min | Max | #1953 P95 | #1953 max |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Total Batch Time (s) | 80 | 36.69 | 36.37 | -0.9% | 32.80 | 51.26 | 57.32 | 13.39 | 57.32 | 52.44 | 57.16 |
| Job, Site 1 (ms) | 80 | 7,756 | 7,660 | -1.2% | 6,576 | 9,353 | 9,697 | 5,749 | 9,697 | 9,439 | 10,058 |
| Job, Site 2 (ms) | 80 | 7,714 | 7,598 | -1.5% | 6,496 | 9,279 | 9,497 | 5,709 | 9,497 | 9,464 | 9,816 |
| Bundle upload step (s) | 61 | 5.59 | 5.62 | +0.5% | 5.25 | 9.18 | 11.65 | 5.19 | 11.65 | 9.30 | 11.72 |
| FPGA load (s) | 40 | 16.19 | 15.83 | -2.2% | 15.60 | 16.63 | 17.59 | 15.54 | 17.59 | 17.62 | 17.68 |
| STATUS during Batches (ms) | 585 | 28.0 | 28.2 | +0.7% | 25.4 | 44.1 | 56.0 | 18.9 | 76.4 | 46.0 | 65.0 |
| SD write I/Os per Batch | 80 | 400 | 347 | -13.1% | 317 | 625 | 768 | 44 | 768 | 681 | 815 |
| SD written per Batch (MiB) | 80 | 4.27 | 3.87 | -9.5% | 3.15 | 5.66 | 11.79 | 0.93 | 11.79 | 6.19 | 12.12 |
| SD time per write (ms) | 80 | 71.3 | 49.0 | -31.2% | 41.4 | 96.1 | 169.4 | 9.5 | 169.4 | 165.6 | 247.4 |
| SD read I/Os per Batch | 80 | BASELINE UNAVAILABLE | 2 | - | 0 | 5 | 83 | 0 | 83 | - | - |
| SD read per Batch (MiB) | 80 | BASELINE UNAVAILABLE | 0.04 | - | 0.00 | 0.12 | 1.10 | 0.00 | 1.10 | - | - |
| SD time per read (ms) | 28 | BASELINE UNAVAILABLE | 4.1 | - | 3.0 | 16.3 | 16.7 | 1.0 | 16.7 | - | - |
| Job state write (ms) | 160 | 59.7 | 59.6 | -0.1% | 45.4 | 149.0 | 278.7 | 28.0 | 305.9 | 140.5 | 491.7 |
| Z2 CPU (%) | 80 | 58.4 | 59.1 | +1.3% | 57.5 | 68.9 | 70.8 | 51.1 | 70.8 | 67.6 | 70.5 |
| Z2 RAM used (MiB) | 80 | 186.1 | 189.0 | +1.6% | 188.9 | 191.9 | 193.4 | 184.6 | 193.4 | 195.1 | 196.2 |
| Z2 RAM available, minimum (MiB) | 80 | 288 | 285 | -0.9% | 280 | 295 | 296 | 274 | 296 | 305 | 306 |
| Runtime RSS (MiB) | 80 | 23.7 | 25.3 | +6.8% | 25.7 | 25.7 | 26.7 | 23.4 | 26.7 | 25.1 | 25.1 |
| Controller CPU (%) | 80 | 1.35 | 1.16 | -13.9% | 1.11 | 1.33 | 1.70 | 1.05 | 1.70 | 1.70 | 2.44 |
| Controller RAM, whole host (MiB) | 80 | 7,572 | 7,580 | +0.1% | 7,577 | 7,610 | 7,631 | 7,557 | 7,631 | 7,603 | 7,629 |
| Manager RSS (MiB) | 80 | 130.6 | 125.6 | -3.9% | 125.6 | 125.7 | 135.1 | 114.5 | 135.1 | 139.0 | 139.0 |
| Production Log per Batch (KiB) | 79 | 37.3 | 34.8 | -6.6% | 35.2 | 35.3 | 35.3 | 33.8 | 35.3 | 37.7 | 37.7 |
| Permanent record per Batch (KiB) | 79 | BASELINE UNAVAILABLE | 7.8 | - | 7.8 | 7.8 | 7.8 | 7.7 | 7.8 | - | - |

| Batch type | n | #1953 mean (s) | New mean (s) | Change |
|---|---|---|---|---|
| same-bundle | 19 | 15.76 | 15.51 | -1.6% |
| reuse | 21 | 30.61 | 30.21 | -1.3% |
| switch | 40 | 49.82 | 49.51 | -0.6% |

Uploads: new 4 full, 57 reused; #1953 4 full, 57 reused. FPGA loads: new 40, #1953 40. STATUS failures during Batches: new 0, #1953 0.

Growth in this stage, per 100 Batches (least squares); quarter means

| Measure | #1929 | New | New, by quarter |
|---|---|---|---|
| Total Batch Time (s) | -0.16 | -0.11 | 36.0, 36.3, 36.1, 36.4 |
| STATUS during Batches (ms) | +0.01 | +0.17 | 28.1, 28.3, 28.3, 28.5 |
| Z2 RAM used (MiB) | -1.21 | -0.91 | 188.6, 183.0, 186.9, 185.6 |
| Runtime RSS (MiB) | -0.34 | -0.04 | 24.9, 24.0, 24.3, 24.7 |
| Controller RAM, whole host (MiB) | +124.32 | +4.52 | 7582.2, 7591.5, 7603.6, 7590.1 |
| Manager RSS (MiB) | -1.41 | +0.29 | 125.7, 126.7, 126.7, 126.7 |

