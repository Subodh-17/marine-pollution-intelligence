# Marine Pollution Intelligence: performance review

| Measure | Result |
|---|---|
| Both networks on one 512 x 512 sample, CPU | 0.40 to 0.42 s, stable over repeats |
| Loading the networks | 0.5 s |
| Front-end script, compressed | 298 kB in five files |
| Live API after sleeping | about 25 s for the first answer (free Render instance) |

No speed change was made; nothing measured was slow enough to need one.

## Findings

None found.

## Evidence and limits

Work of 26 December 2026, on the branch `fix/engineering-excellence`, starting from commit `7f5ae7c` and checked at `5c32c55`. Nothing was deployed. Times come from one Windows laptop and vary between runs.
