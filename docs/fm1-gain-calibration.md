# FM-1 gain calibration

After listening, we trimmed PC 22 (accordion) and PC 25 (YC20) by another 1.5 dB each. Their current gains are −6.0 and +11.5 dB respectively. The measurements below predate those two trims.

Each row compares the same three MIDI phrases before and after adjusting the program gain in `jsons/plus.json`. The reference was the voice selected on the FM-1 during each pass, with PC 38 held at 0 dB. The meter sampled effect 144 before playback.

The difference columns show K-weighted level relative to the FM-1 in dB. Positive values mean louder. Velocities 55, 85 and 112 carry weights of 25%, 50% and 25%. The peak columns show the largest absolute sample in either channel across all three phrases in dBFS. These are measured test results. Other voices, playing dynamics and effects can change the balance.

| PC | Instrument | Old gain (dB) | New gain (dB) | Difference before | Difference after | Peak before | Peak after |
|---:|:---|---:|---:|---:|---:|---:|---:|
| 10 | sfizz-k18 | 10.0 | 4.0 | +3.3 | -2.9 | 2.8 | -3.1 |
| 11 | sfizz-salamander | 13.5 | 2.0 | +7.4 | -5.2 | 8.4 | -4.7 |
| 12 | sfizz-cp80 | 5.0 | 0.0 | +2.5 | -2.6 | 1.5 | -3.3 |
| 13 | sfizz-pianet | 6.5 | -0.5 | +6.9 | +0.0 | 3.3 | -2.8 |
| 14 | sfizz-wurlitzer | 7.0 | -1.0 | +6.4 | -2.3 | 4.6 | -3.8 |
| 15 | sfizz-ep200 | 6.0 | 3.5 | +1.9 | -0.2 | -0.6 | -2.8 |
| 16 | sfizz-rhodes | -0.5 | -3.0 | +2.6 | -0.2 | -2.7 | -4.9 |
| 17 | sfz-electricv-le | 10.5 | 5.5 | +5.0 | -0.4 | 0.6 | -5.8 |
| 18 | sfizz-clav | 20.0 | 10.5 | +2.0 | -7.6 | 6.4 | -1.1 |
| 19 | sfizz-ivy-ambient | 20.0 | 18.0 | -2.8 | -4.8 | -1.4 | -4.2 |
| 20 | sfizz-ivy-close | 19.5 | 7.0 | +7.1 | -7.2 | 9.2 | -3.1 |
| 21 | sfizz-spanish-guitar | 6.5 | -2.0 | +4.8 | -4.1 | 5.4 | -2.1 |
| 22 | sfizz-button-accordion | 1.5 | -4.5 | +6.2 | -0.2 | 1.0 | -6.1 |
| 23 | sf2-westcoast-guitar | 20.0 | 18.0 | -1.5 | -3.8 | -1.1 | -1.4 |
| 24 | sfizz-mdm-guitar | 10.0 | -1.0 | +5.7 | -5.9 | 7.7 | -3.9 |
| 25 | foo-yc20 | 20.0 | 13.0 | +6.6 | -0.5 | 3.6 | -3.1 |
| 26 | sfizz-caveman | 20.0 | 9.0 | +8.5 | -3.1 | 7.7 | -0.7 |
| 27 | bristol-vox | 3.5 | 2.0 | +1.6 | -0.4 | -3.9 | -6.0 |
| 28 | horo-connie | 7.0 | 1.5 | +5.5 | -0.3 | -3.1 | -6.5 |
| 29 | sfizz-lutheal | 20.0 | 14.5 | +2.2 | -3.5 | 2.5 | -4.4 |
| 30 | sf2-dance-organs | 10.0 | 7.5 | +2.7 | -0.5 | -3.1 | -6.1 |
| 31 | mda-epiano | 3.0 | -5.0 | +6.7 | -1.2 | 4.6 | -3.3 |
| 32 | odin2 | 3.0 | 9.0 | -7.8 | -2.7 | -14.5 | -8.6 |
| 33 | PTEQ-mkii | 3.0 | 1.0 | +2.1 | -0.7 | -1.7 | -4.7 |
| 34 | PTEQ-steinwayB | 3.0 | -1.5 | -0.1 | -4.5 | 1.2 | -5.3 |
| 35 | PTEQ-MKIIBowed | 3.0 | 1.0 | -0.6 | -1.5 | -1.0 | -2.2 |
| 36 | PTEQ-steinwayBSombre | 3.0 | -2.5 | +1.0 | -5.0 | 2.1 | -3.8 |
| 37 | PTEQ-W2Bowed | 3.0 | 3.0 | -1.7 | -0.8 | -3.3 | -1.0 |

Across 28 software programs the mean absolute difference dropped from 4.05 to 2.59 dB. Seventeen exceeded full scale on the original test. None exceeded it in the second pass. For highly dynamic instruments the peak constraint can leave soft playing noticeably quieter than the FM-1.

JACK logged missed deadlines during PC 26 (Caveman) on verification and on a separate retest. Its repeat peak was -0.4 dBFS. Treat this program's figures as approximate. The table uses the full verification pass for consistency.
