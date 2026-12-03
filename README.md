# SDN Video QoS experiment bundle

This is a self-contained Mininet/OpenFlow 1.3 starter experiment for an M.Tech project on traffic-aware video streaming. It builds a four-switch topology with two possible h1-h2 routes, launches OS-Ken, generates a 20-second test video if needed, runs a UDP load and downloads the video, then writes a small CSV and controller log.

## Install (Ubuntu VM)

```bash
cd ~/sdn-video-project
chmod +x install.sh run.sh
./install.sh
```

## Run the experiment

```bash
sudo ./run.sh
```

Generated files:
- `sample.mp4`: synthetic video
- `downloaded.mp4`: downloaded copy
- `results/summary.csv`: download size, duration, average throughput
- `results/controller.log`: controller log and path-change messages
- `/tmp/sdn_competitor.log`: UDP test output

## Important research caveat

The controller contains path-selection and rate-monitoring logic, but a successful end-to-end dynamic-switching result is **not guaranteed by this package**. Treat path switching as a result to validate, not as a completed claim. The CSV records a single transfer and is not a sufficient experimental dataset by itself. Repeat controlled runs, compare baseline and congestion-aware cases, and report the actual outcomes. VM timing and CPU/RAM limitations can affect throughput.

## Topology

- Path A: h1-s1-s2-s4-h2
- Path B: h1-s1-s3-s4-h2
- Each link is shaped to 10 Mbps and 5 ms delay.

## Cleanup

```bash
sudo mn -c
```
