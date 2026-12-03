#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"
sudo apt update
sudo apt install -y mininet openvswitch-switch ffmpeg iperf3 python3-venv python3-pip wget
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install os-ken
sudo systemctl enable --now openvswitch-switch
sudo ovs-vsctl set bridge br0 protocols=OpenFlow13 2>/dev/null || true
echo 'Setup installed. Next run: sudo ./run.sh'
