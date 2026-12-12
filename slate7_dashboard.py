#!/usr/bin/env python3

import json
import math
import os
import shlex
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

ROUTER = os.environ.get("SLATE7_ROUTER", "root@192.168.8.1")
SSH_KEY = os.path.expanduser(os.environ.get("SLATE7_SSH_KEY", "~/.ssh/slate7_dashboard"))
MAGICDNS_HOST = os.environ.get("SLATE7_MAGICDNS_HOST", "")
HOST = "127.0.0.1"  # Local-only: HTTP API has no authentication.
PORT = int(os.environ.get("SLATE7_PORT", "8765"))
FAST_INTERVAL = 2
SLOW_INTERVAL = 10
DIAG_INTERVAL = 30
DB_SAMPLE_INTERVAL = 10
RETENTION_DAYS = 30
DATA_DIR = os.path.expanduser(os.environ.get("SLATE7_DATA_DIR", "~/.local/share/slate7-dashboard"))
DB_PATH = os.path.join(DATA_DIR, "slate7_history.db")

os.makedirs(DATA_DIR, exist_ok=True)
state_lock = threading.RLock()
db_lock = threading.RLock()
fast = {}
slow = {}
diag = {}
health = {"fast_ok": 0.0, "slow_ok": 0.0, "diag_ok": 0.0, "fast_err": "", "slow_err": "", "diag_err": "", "db_err": ""}
runtime = {"config_baseline_at": None, "config_changed_at": None, "today_rx_bytes": 0, "today_tx_bytes": 0, "today_reconnects": 0}

FAST_CMD = r'''
TEMP_PATH="$(uci -q get glfan.globals.sysfs)"
DIV="$(uci -q get glfan.globals.div)"
[ -n "$TEMP_PATH" ] || TEMP_PATH="/sys/class/thermal/thermal_zone0/temp"
[ -n "$DIV" ] || DIV="1000"
TEMP_RAW="$(cat "$TEMP_PATH" 2>/dev/null)"
RPM_PATH="$(find /sys/class/hwmon -name fan1_input -type f 2>/dev/null | head -n 1)"
PWM_PATH="$(find /sys/class/hwmon -name pwm1 -type f 2>/dev/null | head -n 1)"
RPM="0"; PWM="0"
[ -z "$RPM_PATH" ] || RPM="$(cat "$RPM_PATH" 2>/dev/null)"
[ -z "$PWM_PATH" ] || PWM="$(cat "$PWM_PATH" 2>/dev/null)"
COOL="$(cat /sys/class/thermal/cooling_device0/cur_state 2>/dev/null)"
TARGET="$(uci -q get glfan.globals.temperature)"
WARN="$(uci -q get glfan.globals.warn_temperature)"
LOAD="$(awk '{print $1}' /proc/loadavg)"
MEMTOTAL="$(awk '/MemTotal:/ {print $2}' /proc/meminfo)"
MEMAVAIL="$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)"
UPTIME="$(awk '{printf "%d", $1}' /proc/uptime)"
CPU_LINE="$(grep '^cpu ' /proc/stat)"
UPLINK="$(ip route show default 2>/dev/null | awk 'NR==1 {print $5}')"
RX=0; TX=0
if [ -n "$UPLINK" ] && [ -e "/sys/class/net/$UPLINK/statistics/rx_bytes" ]; then
  RX="$(cat "/sys/class/net/$UPLINK/statistics/rx_bytes" 2>/dev/null)"
  TX="$(cat "/sys/class/net/$UPLINK/statistics/tx_bytes" 2>/dev/null)"
fi
OVERLAY_USE="$(df -P /overlay 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}')"
[ -n "$OVERLAY_USE" ] || OVERLAY_USE=0
FANSERVICE="$(/etc/init.d/gl_fan status 2>/dev/null)"
printf 'temp=%s\n' "$TEMP_RAW"
printf 'div=%s\n' "$DIV"
printf 'rpm=%s\n' "$RPM"
printf 'pwm=%s\n' "$PWM"
printf 'cool=%s\n' "$COOL"
printf 'target=%s\n' "$TARGET"
printf 'warn=%s\n' "$WARN"
printf 'load=%s\n' "$LOAD"
printf 'memtotal=%s\n' "$MEMTOTAL"
printf 'memavail=%s\n' "$MEMAVAIL"
printf 'uptime=%s\n' "$UPTIME"
printf 'cpu=%s\n' "$CPU_LINE"
printf 'uplink=%s\n' "$UPLINK"
printf 'rx=%s\n' "$RX"
printf 'tx=%s\n' "$TX"
printf 'overlay_use=%s\n' "$OVERLAY_USE"
printf 'fanservice=%s\n' "$FANSERVICE"
'''

SLOW_CMD = r'''
UPLINK="$(ip route show default 2>/dev/null | awk 'NR==1 {print $5}')"
GATEWAY="$(ip route show default 2>/dev/null | awk 'NR==1 {print $3}')"
UPLINK_IP="$(ip -4 addr show dev "$UPLINK" 2>/dev/null | awk '/inet / {print $2; exit}' | cut -d/ -f1)"
UPLINK_TYPE="Unknown"; UPLINK_SSID=""; UPLINK_SIGNAL=""; UPLINK_NOISE=""; UPLINK_BITRATE=""; UPLINK_CHANNEL=""; UPLINK_FREQ=""
WIFI_INFO="$(iwinfo "$UPLINK" info 2>/dev/null)"
if printf '%s\n' "$WIFI_INFO" | grep -q 'Mode: Client'; then
  UPLINK_TYPE="Wi-Fi repeater"
  UPLINK_SSID="$(printf '%s\n' "$WIFI_INFO" | sed -n 's/.*ESSID: "\(.*\)"/\1/p' | head -n 1)"
  UPLINK_SIGNAL="$(printf '%s\n' "$WIFI_INFO" | awk '/Signal:/ {for (i=1;i<=NF;i++) if ($i=="Signal:") {print $(i+1); exit}}')"
  UPLINK_NOISE="$(printf '%s\n' "$WIFI_INFO" | awk '/Noise:/ {for (i=1;i<=NF;i++) if ($i=="Noise:") {print $(i+1); exit}}')"
  UPLINK_BITRATE="$(printf '%s\n' "$WIFI_INFO" | awk '/Bit Rate:/ {print $3; exit}')"
  UPLINK_CHANNEL="$(printf '%s\n' "$WIFI_INFO" | awk '/Channel:/ {for (i=1;i<=NF;i++) if ($i=="Channel:") {print $(i+1); exit}}')"
  UPLINK_FREQ="$(printf '%s\n' "$WIFI_INFO" | sed -n 's/.*Channel: [^ ]* (\([^)]*\)).*/\1/p' | head -n 1)"
elif [ -n "$UPLINK" ]; then
  case "$UPLINK" in eth*|wan*) UPLINK_TYPE="Ethernet" ;; *) UPLINK_TYPE="Interface" ;; esac
fi
UPLINK_CONNECTED=0
[ -n "$UPLINK" ] && [ -n "$UPLINK_IP" ] && UPLINK_CONNECTED=1
SSID_WLAN0="$(iwinfo wlan0 info 2>/dev/null | sed -n 's/.*ESSID: "\(.*\)"/\1/p' | head -n 1)"
SSID_WLAN01="$(iwinfo wlan01 info 2>/dev/null | sed -n 's/.*ESSID: "\(.*\)"/\1/p' | head -n 1)"
SSID_WLAN1="$(iwinfo wlan1 info 2>/dev/null | sed -n 's/.*ESSID: "\(.*\)"/\1/p' | head -n 1)"
count_clients(){ iwinfo "$1" assoclist 2>/dev/null | awk '/^[0-9A-Fa-f][0-9A-Fa-f]:/ {c++} END {print c+0}'; }
C0="$(count_clients wlan0)"; C01="$(count_clients wlan01)"; C1="$(count_clients wlan1)"; CT=$((C0+C01+C1))
for IFACE in wlan0 wlan01 wlan1; do
  iwinfo "$IFACE" assoclist 2>/dev/null | awk -v iface="$IFACE" '/^[0-9A-Fa-f][0-9A-Fa-f]:/ {n++; printf "assoc_%s_%d=%s|%s\n",iface,n,$1,$2}'
done
awk 'NF>=4 {printf "lease_%d=%s|%s|%s\n",NR,$2,$3,$4}' /tmp/dhcp.leases 2>/dev/null
TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1)"; TS_OUT="$(tailscale status 2>&1)"
if printf '%s\n' "$TS_OUT" | grep -q 'Logged out'; then TS_STATE="Logged out"; elif [ -n "$TS_IP" ]; then TS_STATE="Running"; else TS_STATE="Unavailable"; fi
TS_HEALTH="$(printf '%s\n' "$TS_OUT" | sed -n 's/^#     - //p' | head -n 1)"
SYSTEM_DNS_OK=0; MAGICDNS_OK=0
nslookup example.com 127.0.0.1 >/dev/null 2>&1 && SYSTEM_DNS_OK=1
nslookup __MAGICDNS_HOST__ 100.100.100.100 >/dev/null 2>&1 && MAGICDNS_OK=1
VPN_STATE="Off"
ubus call network.interface.wgclient1 status 2>/dev/null | grep -q '"up": true' && VPN_STATE="WireGuard"
[ "$VPN_STATE" = "Off" ] && ps w 2>/dev/null | grep -q '[o]penvpn' && VPN_STATE="OpenVPN"
OPENWRT_VERSION="$(. /etc/openwrt_release 2>/dev/null; printf '%s' "$DISTRIB_RELEASE")"
KERNEL_VERSION="$(uname -r 2>/dev/null)"
TS_VERSION="$(tailscale version 2>/dev/null | head -n 1)"
if command -v sha256sum >/dev/null 2>&1; then H=sha256sum; else H=md5sum; fi
CONFIG_HASH="$(cat /etc/config/network /etc/config/wireless /etc/config/dhcp /etc/config/firewall 2>/dev/null | $H | awk '{print $1}')"
printf 'uplink=%s\n' "$UPLINK"
printf 'gateway=%s\n' "$GATEWAY"
printf 'uplink_ip=%s\n' "$UPLINK_IP"
printf 'uplink_type=%s\n' "$UPLINK_TYPE"
printf 'uplink_ssid=%s\n' "$UPLINK_SSID"
printf 'uplink_signal=%s\n' "$UPLINK_SIGNAL"
printf 'uplink_noise=%s\n' "$UPLINK_NOISE"
printf 'uplink_bitrate=%s\n' "$UPLINK_BITRATE"
printf 'uplink_channel=%s\n' "$UPLINK_CHANNEL"
printf 'uplink_freq=%s\n' "$UPLINK_FREQ"
printf 'uplink_connected=%s\n' "$UPLINK_CONNECTED"
printf 'wifi_clients=%s\n' "$CT"
printf 'clients_wlan0=%s\n' "$C0"
printf 'clients_wlan01=%s\n' "$C01"
printf 'clients_wlan1=%s\n' "$C1"
printf 'ssid_wlan0=%s\n' "$SSID_WLAN0"
printf 'ssid_wlan01=%s\n' "$SSID_WLAN01"
printf 'ssid_wlan1=%s\n' "$SSID_WLAN1"
printf 'tailscale_state=%s\n' "$TS_STATE"
printf 'tailscale_ip=%s\n' "$TS_IP"
printf 'tailscale_health=%s\n' "$TS_HEALTH"
printf 'system_dns_ok=%s\n' "$SYSTEM_DNS_OK"
printf 'magicdns_ok=%s\n' "$MAGICDNS_OK"
printf 'vpn_state=%s\n' "$VPN_STATE"
printf 'openwrt_version=%s\n' "$OPENWRT_VERSION"
printf 'kernel_version=%s\n' "$KERNEL_VERSION"
printf 'tailscale_version=%s\n' "$TS_VERSION"
printf 'config_hash=%s\n' "$CONFIG_HASH"
'''.replace("__MAGICDNS_HOST__", shlex.quote(MAGICDNS_HOST))

DIAG_CMD = r'''
ping_stats(){
  OUT="$(ping -c 3 -W 1 "$1" 2>&1)"
  LOSS="$(printf '%s\n' "$OUT" | sed -n 's/.* \([0-9][0-9]*\)% packet loss.*/\1/p' | tail -n 1)"
  AVG="$(printf '%s\n' "$OUT" | sed -n 's/.*= [0-9.]*\/\([0-9.]*\)\/[0-9.]*.*/\1/p' | tail -n 1)"
  [ -n "$LOSS" ] || LOSS=100
  printf '%s|%s' "$LOSS" "$AVG"
}
UPLINK="$(ip route show default 2>/dev/null | awk 'NR==1 {print $5}')"
GATEWAY="$(ip route show default 2>/dev/null | awk 'NR==1 {print $3}')"
ROUTE=0; PRESENT=0
[ -n "$UPLINK" ] && ROUTE=1
[ -n "$UPLINK" ] && ip link show "$UPLINK" >/dev/null 2>&1 && PRESENT=1
GR="100|"; [ -n "$GATEWAY" ] && GR="$(ping_stats "$GATEWAY")"
IR="$(ping_stats 1.1.1.1)"
printf 'default_route_ok=%s\n' "$ROUTE"
printf 'uplink_present=%s\n' "$PRESENT"
printf 'gateway_loss=%s\n' "${GR%%|*}"
printf 'gateway_ms=%s\n' "${GR#*|}"
printf 'internet_loss=%s\n' "${IR%%|*}"
printf 'internet_ms=%s\n' "${IR#*|}"
'''

HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Slate 7 Health</title>
<style>
:root{--bg:#111315;--panel:#1b1e21;--border:#34393e;--text:#f2f4f5;--muted:#9ca6ad;--good:#75c893;--warn:#e2bd68;--bad:#e77777;--info:#6eb6df;--accent:#f0a35e;--cpu:#9d8be5;--grid:#34393e}*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font-family:system-ui,-apple-system,"Segoe UI",sans-serif}main{width:min(1240px,calc(100% - 32px));margin:28px auto 50px}header{display:flex;justify-content:space-between;gap:20px;align-items:center}h1{margin:0;font-size:27px}.sub,.secondary,footer{color:var(--muted)}.sub{font-size:14px;margin-top:5px}.status{display:flex;align-items:center;gap:8px;padding:7px 12px;background:var(--panel);border:1px solid var(--border);border-radius:99px;font-size:13px}.dot{width:9px;height:9px;border-radius:50%;background:var(--bad)}.dot.ok{background:var(--good)}.banner{display:none;padding:12px 14px;border-radius:10px;margin:12px 0;font-size:13px}.critical{background:#351f1f;border:1px solid var(--bad);color:#ffdada}.warning{background:#342f1e;border:1px solid var(--warn);color:#ffe8ad}.info{background:#1c2c35;border:1px solid var(--info);color:#d7efff}.section{display:flex;justify-content:space-between;align-items:center;gap:12px;margin:24px 0 10px;color:var(--muted);font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase}.grid{display:grid;grid-template-columns:repeat(4,1fr);gap:14px}.card,.diag,.chart,details{background:var(--panel);border:1px solid var(--border);border-radius:12px}.card{padding:18px;min-height:112px}.label{font-size:13px;color:var(--muted);margin-bottom:11px}.value{font-size:28px;font-weight:650;overflow-wrap:anywhere}.value.small{font-size:20px}.secondary{font-size:12px;margin-top:6px;line-height:1.4}.good{color:var(--good)}.warn{color:var(--warn)}.bad{color:var(--bad)}.diaggrid{display:grid;grid-template-columns:repeat(6,1fr);gap:10px}.diag{padding:12px}.diag .label{font-size:11px}.diag strong{font-size:15px}.charts{display:grid;grid-template-columns:1fr 1fr;gap:14px}.chart{padding:16px}.charthead{display:flex;justify-content:space-between;font-size:13px;margin-bottom:10px}.charthead span:last-child{color:var(--muted);font-size:11px}canvas{width:100%;height:220px;display:block}.ranges{display:flex;gap:6px;flex-wrap:wrap}.ranges button{background:var(--panel);color:var(--muted);border:1px solid var(--border);border-radius:8px;padding:6px 9px}.ranges button.active{color:var(--text);border-color:var(--accent)}summary{cursor:pointer;padding:15px 17px;font-weight:600}.tablewrap{overflow-x:auto;border-top:1px solid var(--border)}table{width:100%;border-collapse:collapse;font-size:12px}th,td{text-align:left;padding:9px 11px;border-bottom:1px solid var(--border);white-space:nowrap}th{color:var(--muted)}footer{text-align:center;font-size:11px;margin-top:28px;line-height:1.5}@media(max-width:900px){.grid{grid-template-columns:repeat(2,1fr)}.diaggrid{grid-template-columns:repeat(3,1fr)}.charts{grid-template-columns:1fr}}@media(max-width:520px){main{width:calc(100% - 20px)}header,.section{align-items:flex-start;flex-direction:column}.diaggrid{grid-template-columns:1fr 1fr}.card{padding:14px}.value{font-size:23px}.value.small{font-size:17px}}
</style></head><body><main>
<header><div><h1>Slate 7 Health</h1><div class="sub">GL.iNet GL-BE3600 · local router monitoring</div></div><div class="status"><span id="dot" class="dot"></span><span id="status">Connecting...</span></div></header>
<div id="critical" class="banner critical"></div><div id="warning" class="banner warning"></div><div id="info" class="banner info"></div>
<div class="section">System</div><section class="grid">
<div class="card"><div class="label">Temperature</div><div id="temp" class="value">--</div><div id="tempd" class="secondary">--</div></div>
<div class="card"><div class="label">Fan Speed</div><div id="rpm" class="value">--</div><div id="fanstate" class="secondary">--</div></div>
<div class="card"><div class="label">CPU Utilization</div><div id="cpu" class="value">--</div><div id="load" class="secondary">--</div></div>
<div class="card"><div class="label">Memory Usage</div><div id="mem" class="value">--</div><div class="secondary">Available-memory calculation</div></div>
<div class="card"><div class="label">Fan Output</div><div id="pwm" class="value small">--</div><div id="cool" class="secondary">--</div></div>
<div class="card"><div class="label">Fan Control</div><div id="target" class="value small">--</div><div id="warnT" class="secondary">--</div></div>
<div class="card"><div class="label">Writable Storage</div><div id="storage" class="value small">--</div><div class="secondary">/overlay</div></div>
<div class="card"><div class="label">Uptime</div><div id="uptime" class="value small">--</div><div id="fanservice" class="secondary">--</div></div>
</section>
<div class="section">Network</div><section class="grid">
<div class="card"><div class="label">Internet Uplink</div><div id="uplinktype" class="value small">--</div><div id="uplinkdetail" class="secondary">--</div></div>
<div class="card"><div class="label">Uplink Address</div><div id="uplinkip" class="value small">--</div><div id="gateway" class="secondary">--</div></div>
<div class="card"><div class="label">Download</div><div id="down" class="value small">--</div><div class="secondary">Live receive rate</div></div>
<div class="card"><div class="label">Upload</div><div id="up" class="value small">--</div><div class="secondary">Live transmit rate</div></div>
<div class="card"><div class="label">Internet Quality</div><div id="latency" class="value small">--</div><div id="loss" class="secondary">--</div></div>
<div class="card"><div class="label">Wi-Fi Uplink Quality</div><div id="signal" class="value small">--</div><div id="wifiquality" class="secondary">--</div></div>
<div class="card"><div class="label">Wi-Fi Clients</div><div id="clients" class="value">--</div><div id="clientbreak" class="secondary">--</div></div>
<div class="card"><div class="label">Today's Traffic</div><div id="today" class="value small">--</div><div class="secondary">Observed on active uplink</div></div>
<div class="card"><div class="label">Tailscale</div><div id="tailscale" class="value small">--</div><div id="tailscaled" class="secondary">--</div></div>
<div class="card"><div class="label">GL.iNet VPN Client</div><div id="vpn" class="value small">--</div><div class="secondary">WireGuard / OpenVPN</div></div>
<div class="card"><div class="label">Uplink Reconnects</div><div id="reconnects" class="value small">--</div><div class="secondary">Detected today</div></div>
<div class="card"><div class="label">Configuration</div><div id="config" class="value small">--</div><div id="configd" class="secondary">--</div></div>
</section>
<div class="section">Diagnostics</div><section class="diaggrid">
<div class="diag"><div class="label">Default Route</div><strong id="droute">--</strong><div id="drouted" class="secondary">--</div></div>
<div class="diag"><div class="label">Uplink Interface</div><strong id="duplink">--</strong><div id="duplinkd" class="secondary">--</div></div>
<div class="diag"><div class="label">Gateway</div><strong id="dgateway">--</strong><div id="dgatewayd" class="secondary">--</div></div>
<div class="diag"><div class="label">Internet</div><strong id="dinternet">--</strong><div id="dinternetd" class="secondary">--</div></div>
<div class="diag"><div class="label">DNS</div><strong id="ddns">--</strong><div class="secondary">OpenWrt resolver</div></div>
<div class="diag"><div class="label">MagicDNS</div><strong id="dmagic">--</strong><div class="secondary">Tailscale resolver</div></div>
</section>
<div class="section">Connected Wi-Fi Devices</div><details><summary id="clientsummary">Connected devices</summary><div class="tablewrap"><table><thead><tr><th>Device</th><th>IP</th><th>Network</th><th>Interface</th><th>Signal</th><th>MAC</th></tr></thead><tbody id="clienttable"></tbody></table></div></details>
<div class="section">System Information</div><section class="grid">
<div class="card"><div class="label">OpenWrt</div><div id="openwrt" class="value small">--</div><div class="secondary">Firmware base</div></div>
<div class="card"><div class="label">Kernel</div><div id="kernel" class="value small">--</div><div class="secondary">Linux kernel</div></div>
<div class="card"><div class="label">Tailscale Version</div><div id="tsver" class="value small">--</div><div class="secondary">Router package</div></div>
<div class="card"><div class="label">History Database</div><div id="db" class="value small">--</div><div id="dbd" class="secondary">--</div></div>
</section>
<div class="section"><span>History</span><div class="ranges"><button class="active" data-range="30m">30m</button><button data-range="1h">1h</button><button data-range="24h">24h</button><button data-range="7d">7d</button><button data-range="30d">30d</button></div></div>
<section class="charts">
<div class="chart"><div class="charthead"><span>Temperature</span><span>°C</span></div><canvas id="ctemp"></canvas></div>
<div class="chart"><div class="charthead"><span>Fan Speed</span><span>RPM</span></div><canvas id="crpm"></canvas></div>
<div class="chart"><div class="charthead"><span>CPU Utilization</span><span>%</span></div><canvas id="ccpu"></canvas></div>
<div class="chart"><div class="charthead"><span>Network Throughput</span><span>Mbps</span></div><canvas id="cnet"></canvas></div>
<div class="chart"><div class="charthead"><span>Wi-Fi Signal</span><span>dBm</span></div><canvas id="csignal"></canvas></div>
<div class="chart"><div class="charthead"><span>Internet Latency</span><span>ms</span></div><canvas id="clat"></canvas></div>
</section><footer id="footer">Waiting for health information...</footer>
<script>
let range="30m",hist=[]
const $=id=>document.getElementById(id)
function text(id,v){$(id).textContent=v}
function cls(id,s){$(id).classList.remove("good","warn","bad");if(s)$(id).classList.add(s)}
function fmtMbps(v){v=Number(v||0);return v<.01?"0 Mbps":v<1?`${v.toFixed(2)} Mbps`:v<100?`${v.toFixed(1)} Mbps`:`${v.toFixed(0)} Mbps`}
function fmtBytes(v){v=Number(v||0);let u=["B","KB","MB","GB","TB"],i=0;while(v>=1000&&i<u.length-1){v/=1000;i++}let d=i===0?0:v>=100?0:v>=10?1:2;return `${v.toFixed(d)} ${u[i]}`}
function up(s){s=Number(s||0);let d=Math.floor(s/86400);s%=86400;let h=Math.floor(s/3600);s%=3600;let m=Math.floor(s/60);return d?`${d}d ${h}h ${m}m`:h?`${h}h ${m}m`:`${m}m`}
function age(s){if(s==null)return"--";s=Math.max(0,Number(s));return s<10?"just now":s<60?`${Math.round(s)}s ago`:s<3600?`${Math.round(s/60)}m ago`:s<86400?`${Math.round(s/3600)}h ago`:`${Math.round(s/86400)}d ago`}
function diag(id,ok,a="Healthy",b="Failed"){text(id,ok?a:b);cls(id,ok?"good":"bad")}
function banners(a){for(let k of ["critical","warning","info"]){let e=$(k),m=(a||[]).filter(x=>x.severity===k).map(x=>x.message);e.style.display=m.length?"block":"none";e.textContent=m.join(" · ")}}
function clients(rows){let b=$("clienttable");b.replaceChildren();text("clientsummary",`Connected devices (${rows.length})`);if(!rows.length){let tr=document.createElement("tr"),td=document.createElement("td");td.colSpan=6;td.textContent="No associated Wi-Fi clients detected.";tr.appendChild(td);b.appendChild(tr);return}for(let r of rows){let tr=document.createElement("tr");for(let v of [r.hostname||"Unknown",r.ip||"--",r.ssid||"--",r.interface||"--",r.signal!=null?`${r.signal} dBm`:"--",r.mac||"--"]){let td=document.createElement("td");td.textContent=v;tr.appendChild(td)}b.appendChild(tr)}}
function canvas(id){let c=$(id),r=c.getBoundingClientRect(),d=devicePixelRatio||1;c.width=r.width*d;c.height=r.height*d;let x=c.getContext("2d");x.scale(d,d);return[x,r.width,r.height]}
function line(id,field,color,opt={}){let[x,w,h]=canvas(id),p=hist.filter(v=>v[field]!=null).map(v=>({v:Number(v[field]),l:v.label})).filter(v=>Number.isFinite(v.v));if(!p.length)return;let vals=p.map(v=>v.v),min=Math.min(...vals),max=Math.max(...vals);if(opt.zero){min=0;max=Math.max(max,opt.minmax||1)}else{min-=opt.pad??3;max+=opt.pad??3}if(max===min)max=min+1;let L=46,R=10,T=10,B=24;x.font="11px system-ui";x.strokeStyle=getComputedStyle(document.documentElement).getPropertyValue("--grid");x.fillStyle=getComputedStyle(document.documentElement).getPropertyValue("--muted");for(let i=0;i<=4;i++){let y=T+(h-T-B)*i/4;x.beginPath();x.moveTo(L,y);x.lineTo(w-R,y);x.stroke();let v=max-(max-min)*i/4;x.fillText(Math.round(v).toString(),3,y+4)}x.strokeStyle=color;x.lineWidth=2;x.beginPath();p.forEach((q,i)=>{let X=L+(w-L-R)*i/Math.max(p.length-1,1),Y=T+(max-q.v)/(max-min)*(h-T-B);i?x.lineTo(X,Y):x.moveTo(X,Y)});x.stroke();x.fillStyle=getComputedStyle(document.documentElement).getPropertyValue("--muted");x.fillText(p[0].l||"",L,h-5);let t=p[p.length-1].l||"";x.fillText(t,w-R-x.measureText(t).width,h-5)}
function net(){let[x,w,h]=canvas("cnet"),p=hist.filter(v=>v.down_mbps!=null&&v.up_mbps!=null).map(v=>({d:Number(v.down_mbps),u:Number(v.up_mbps),l:v.label})).filter(v=>Number.isFinite(v.d)&&Number.isFinite(v.u));if(!p.length)return;let max=Math.max(1,...p.map(v=>v.d),...p.map(v=>v.u))*1.15,L=46,R=10,T=10,B=24,css=getComputedStyle(document.documentElement),mut=css.getPropertyValue("--muted"),grid=css.getPropertyValue("--grid");x.font="11px system-ui";x.strokeStyle=grid;x.fillStyle=mut;for(let i=0;i<=4;i++){let y=T+(h-T-B)*i/4;x.beginPath();x.moveTo(L,y);x.lineTo(w-R,y);x.stroke();x.fillText((max*(1-i/4)).toFixed(max<10?1:0),3,y+4)}for(let [f,c] of [["d","#75c893"],["u","#e2bd68"]]){x.strokeStyle=c;x.lineWidth=2;x.beginPath();p.forEach((q,i)=>{let X=L+(w-L-R)*i/Math.max(p.length-1,1),Y=T+(max-q[f])/max*(h-T-B);i?x.lineTo(X,Y):x.moveTo(X,Y)});x.stroke()}x.fillStyle=mut;x.fillText(p[0].l||"",L,h-5);let t=p[p.length-1].l||"";x.fillText(t,w-R-x.measureText(t).width,h-5)}
function charts(){let css=getComputedStyle(document.documentElement);line("ctemp","temp",css.getPropertyValue("--accent"),{pad:3});line("crpm","rpm",css.getPropertyValue("--info"),{zero:true,minmax:500});line("ccpu","cpu_percent",css.getPropertyValue("--cpu"),{zero:true,minmax:100});net();line("csignal","signal",css.getPropertyValue("--info"),{pad:5});line("clat","internet_ms",css.getPropertyValue("--good"),{zero:true,minmax:20})}
async function getHist(){try{let r=await fetch(`/api/history?range=${range}`,{cache:"no-store"}),d=await r.json();if(d.ok){hist=d.history||[];charts()}}catch(e){}}
async function refresh(){try{let r=await fetch("/api/status",{cache:"no-store"}),d=await r.json();if(!d.ok)throw Error(d.error||"Router unavailable");$("dot").classList.add("ok");text("status","Router online");text("temp",`${d.temp.toFixed(1)} °C`);cls("temp",d.temp>=d.warn?"bad":d.temp>=d.target?"warn":"good");text("tempd",`Target ${d.target} °C · Warning ${d.warn} °C`);text("rpm",`${d.rpm} RPM`);text("fanstate",d.rpm>0?"Fan running":"Fan stopped");text("cpu",`${d.cpu_percent.toFixed(1)}%`);text("load",`1-minute load ${d.load.toFixed(2)} · 4 cores`);text("mem",`${d.memory_percent.toFixed(1)}%`);text("pwm",`${d.pwm_percent.toFixed(0)}%`);text("cool",`Cooling state ${d.cool} / 255`);text("target",`${d.target} °C`);text("warnT",`Warning ${d.warn} °C`);text("storage",`${d.overlay_use.toFixed(0)}% used`);text("uptime",up(d.uptime));text("fanservice",`gl_fan: ${d.fanservice||"unknown"}`);text("uplinktype",d.uplink_type||"Unknown");text("uplinkdetail",`${d.uplink||"--"}${d.uplink_ssid?` · ${d.uplink_ssid}`:""}`);text("uplinkip",d.uplink_ip||"--");text("gateway",d.gateway?`Gateway ${d.gateway}`:"Gateway --");text("down",fmtMbps(d.down_mbps));text("up",fmtMbps(d.up_mbps));text("latency",d.internet_ms!=null?`${d.internet_ms.toFixed(1)} ms`:"Unreachable");text("loss",d.internet_loss!=null?`Packet loss ${d.internet_loss.toFixed(0)}%`:"Packet loss --");text("signal",d.uplink_signal!=null?`${d.uplink_signal} dBm`:"N/A");let q=[];if(d.uplink_noise!=null)q.push(`Noise ${d.uplink_noise} dBm`);if(d.uplink_snr!=null)q.push(`SNR ${d.uplink_snr} dB`);if(d.uplink_bitrate)q.push(`${d.uplink_bitrate} Mbit/s`);if(d.uplink_channel)q.push(`Ch ${d.uplink_channel}`);text("wifiquality",q.join(" · ")||"Non-Wi-Fi uplink");text("clients",d.wifi_clients??"--");text("clientbreak",`2.4G ${d.clients_wlan0??0} · Guest ${d.clients_wlan01??0} · 5G ${d.clients_wlan1??0}`);text("today",`↓ ${fmtBytes(d.today_rx_bytes)} · ↑ ${fmtBytes(d.today_tx_bytes)}`);text("tailscale",d.tailscale_state||"Unknown");cls("tailscale",d.tailscale_state==="Running"?"good":"warn");text("tailscaled",`${d.tailscale_ip?`Router IP ${d.tailscale_ip} · `:""}${d.system_dns_ok===1?"DNS ✓":"DNS ✕"} · ${d.magicdns_ok===1?"MagicDNS ✓":"MagicDNS ✕"}${d.tailscale_health&&d.system_dns_ok===1&&d.magicdns_ok===1?" · Internal health warning present":""}`);text("vpn",d.vpn_state||"Off");text("reconnects",d.today_reconnects??0);text("config",d.config_changed_at?"Changed":"Monitoring");cls("config",d.config_changed_at?"warn":"good");text("configd",d.config_changed_at?`Last detected ${age(Date.now()/1000-d.config_changed_at)}`:d.config_baseline_at?`No changes since baseline · ${age(Date.now()/1000-d.config_baseline_at)}`:"Establishing baseline");diag("droute",d.default_route_ok===1,"Present","Missing");text("drouted",d.uplink||"--");diag("duplink",d.uplink_present===1,"Present","Missing");text("duplinkd",d.uplink_connected===1?"Connected":"Not connected");diag("dgateway",d.gateway_loss!=null&&d.gateway_loss<100,"Reachable","Unreachable");text("dgatewayd",d.gateway_ms!=null?`${d.gateway_ms.toFixed(1)} ms · ${d.gateway_loss.toFixed(0)}% loss`:`${d.gateway_loss??"--"}% loss`);diag("dinternet",d.internet_loss!=null&&d.internet_loss<100,"Reachable","Unreachable");text("dinternetd",d.internet_ms!=null?`${d.internet_ms.toFixed(1)} ms · ${d.internet_loss.toFixed(0)}% loss`:`${d.internet_loss??"--"}% loss`);diag("ddns",d.system_dns_ok===1);diag("dmagic",d.magicdns_ok===1);text("openwrt",d.openwrt_version||"--");text("kernel",d.kernel_version||"--");text("tsver",d.tailscale_version||"--");text("db",d.db_status||"Unknown");cls("db",d.db_status==="Healthy"?"good":"warn");text("dbd",`${d.history_days} day retention · SQLite on Fedora`);clients(d.clients||[]);banners(d.alerts||[]);text("footer",`Router sample ${age(d.sample_age)} · SSH ${d.ssh_status} · History DB ${d.db_status} · ${d.last_collection_error?`Last error: ${d.last_collection_error}`:"Last collection error: none"}`)}catch(e){$("dot").classList.remove("ok");text("status","Router offline");$("critical").textContent=e.message;$("critical").style.display="block"}}
document.querySelectorAll(".ranges button").forEach(b=>b.addEventListener("click",()=>{range=b.dataset.range;document.querySelectorAll(".ranges button").forEach(x=>x.classList.toggle("active",x===b));getHist()}));refresh();getHist();setInterval(refresh,2000);setInterval(getHist,10000);addEventListener("resize",charts)
</script></main></body></html>'''

def parse(text):
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out

def p_int(d, k, default=0):
    try: return int(float(d.get(k, default)))
    except Exception: return default

def p_float(d, k, default=0.0):
    try: return float(d.get(k, default))
    except Exception: return default

def p_opt(d, k):
    v = d.get(k, "")
    if v == "": return None
    try: return float(v)
    except Exception: return None

def cpu_times(line):
    try:
        p = line.split(); n = [int(x) for x in p[1:]]
        if not p or p[0] != "cpu" or len(n) < 4: return None, None
        return sum(n), n[3] + (n[4] if len(n) > 4 else 0)
    except Exception: return None, None

def ssh(cmd, timeout=8):
    cp = os.path.expanduser("~/.ssh/slate7-dashboard-%C")
    args = ["ssh", "-i", SSH_KEY, "-o", "BatchMode=yes", "-o", "PasswordAuthentication=no", "-o", "ConnectTimeout=3", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=1", "-o", "ControlMaster=auto", "-o", "ControlPersist=60", "-o", f"ControlPath={cp}", ROUTER, cmd]
    r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0: raise RuntimeError(r.stderr.strip() or "SSH connection failed")
    return parse(r.stdout)

def init_db():
    global db
    db = sqlite3.connect(DB_PATH, check_same_thread=False)
    with db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        db.execute("CREATE TABLE IF NOT EXISTS samples(ts REAL PRIMARY KEY,temp REAL,rpm INTEGER,cpu REAL,memory REAL,down REAL,up REAL,signal REAL,noise REAL,snr REAL,link REAL,internet_ms REAL,internet_loss REAL,clients INTEGER,storage REAL)")
        db.execute("CREATE TABLE IF NOT EXISTS daily(day TEXT PRIMARY KEY,rx INTEGER NOT NULL DEFAULT 0,tx INTEGER NOT NULL DEFAULT 0,reconnects INTEGER NOT NULL DEFAULT 0)")
        db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT)")

def meta_get(k, default=""):
    with db_lock: row = db.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
    return row[0] if row else default

def meta_set(k, v):
    with db_lock:
        with db: db.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, str(v)))

def daily_get():
    day = datetime.now().strftime("%Y-%m-%d")
    with db_lock: row = db.execute("SELECT rx,tx,reconnects FROM daily WHERE day=?", (day,)).fetchone()
    return tuple(map(int, row)) if row else (0, 0, 0)

def daily_add(rx=0, tx=0, reconnects=0):
    day = datetime.now().strftime("%Y-%m-%d")
    with db_lock:
        with db: db.execute("INSERT INTO daily(day,rx,tx,reconnects) VALUES(?,?,?,?) ON CONFLICT(day) DO UPDATE SET rx=daily.rx+excluded.rx,tx=daily.tx+excluded.tx,reconnects=daily.reconnects+excluded.reconnects", (day, max(0,int(rx)), max(0,int(tx)), max(0,int(reconnects))))

def parse_clients(v):
    leases = {}
    for k, x in v.items():
        if k.startswith("lease_"):
            p = x.split("|", 2)
            if len(p) == 3: leases[p[0].lower()] = {"ip": p[1], "hostname": "" if p[2] == "*" else p[2]}
    ssid = {"wlan0": v.get("ssid_wlan0", ""), "wlan01": v.get("ssid_wlan01", ""), "wlan1": v.get("ssid_wlan1", "")}
    out = []
    for k, x in v.items():
        if not k.startswith("assoc_"): continue
        p = x.split("|", 1)
        if len(p) != 2: continue
        iface = next((i for i in ("wlan01", "wlan0", "wlan1") if k.startswith(f"assoc_{i}_")), "")
        try: sig = int(float(p[1]))
        except Exception: sig = None
        l = leases.get(p[0].lower(), {})
        out.append({"mac": p[0].upper(), "ip": l.get("ip", ""), "hostname": l.get("hostname", ""), "interface": iface, "ssid": ssid.get(iface, ""), "signal": sig})
    return sorted(out, key=lambda x: (x["hostname"] or x["mac"]).lower())

def snapshot():
    now = time.time()
    with state_lock:
        s = {**slow, **diag, **fast, **runtime}; h = dict(health)
    age = now - h["fast_ok"] if h["fast_ok"] else None
    s["sample_age"] = age; s["ok"] = age is not None and age < 8; s["ssh_status"] = "Healthy" if s["ok"] else "Stale"; s["db_status"] = "Healthy" if not h["db_err"] else "Error"; s["history_days"] = RETENTION_DAYS
    errs = [h["fast_err"], h["slow_err"], h["diag_err"], h["db_err"]]; s["last_collection_error"] = next((x for x in errs if x), "")
    a = []
    if s.get("temp") is not None and s.get("warn") is not None and s["temp"] >= s["warn"]: a.append({"severity":"critical","message":f"Router temperature is {s['temp']:.1f} °C, at or above the warning threshold."})
    elif s.get("temp") is not None and s.get("target") is not None and s["temp"] >= s["target"]: a.append({"severity":"warning","message":f"Router temperature is above the {s['target']:.0f} °C fan target."})
    if s.get("pwm",0) >= 50 and s.get("rpm",0) == 0 and s.get("temp",0) >= s.get("target",999): a.append({"severity":"critical","message":"Fan output is commanded but no fan RPM is being reported."})
    if s.get("loss_offline_streak",0) >= 3: a.append({"severity":"critical","message":"Internet appears offline: 100% packet loss for 3 consecutive checks."})
    elif s.get("loss_critical_streak",0) >= 3: a.append({"severity":"critical","message":f"Sustained Internet packet loss is high at {s.get('internet_loss',0):.0f}% for 3 consecutive checks."})
    elif s.get("loss_warn_streak",0) >= 3: a.append({"severity":"warning","message":f"Sustained Internet packet loss is elevated at {s.get('internet_loss',0):.0f}% for 3 consecutive checks."})
    if s.get("system_dns_ok") == 0: a.append({"severity":"critical","message":"Normal DNS resolution is failing."})
    if s.get("magicdns_ok") == 0: a.append({"severity":"warning","message":"Tailscale MagicDNS resolution is failing."})
    if s.get("tailscale_state") and s["tailscale_state"] != "Running": a.append({"severity":"warning","message":f"Tailscale state is {s['tailscale_state']}."})
    if s.get("uplink_type") == "Wi-Fi repeater" and s.get("uplink_signal") is not None and s["uplink_signal"] <= -75: a.append({"severity":"warning","message":f"Wi-Fi uplink signal is weak at {s['uplink_signal']:.0f} dBm."})
    if s.get("overlay_use",0) >= 85: a.append({"severity":"warning","message":f"Writable router storage is {s['overlay_use']:.0f}% full."})
    if s.get("memory_percent",0) >= 90: a.append({"severity":"warning","message":f"Router memory usage is high at {s['memory_percent']:.1f}%."})
    s["alerts"] = a
    if not s["ok"]: s["error"] = h["fast_err"] or "Router data is stale"
    return s

def fast_loop():
    pct = pci = None; prx = ptx = None; pif = None; ptime = None; pend_rx = pend_tx = 0; last_db = last_clean = 0
    saved_if, saved_rx, saved_tx = meta_get("last_uplink"), meta_get("last_rx"), meta_get("last_tx")
    if saved_if:
        pif = saved_if
        try: prx, ptx = int(saved_rx), int(saved_tx)
        except Exception: pass
    while True:
        started = time.monotonic()
        try:
            v = ssh(FAST_CMD)
            div = p_float(v,"div",1000) or 1000; temp = p_float(v,"temp")/div; mt=p_float(v,"memtotal"); ma=p_float(v,"memavail"); mem=((mt-ma)/mt*100) if mt else 0
            ct, ci = cpu_times(v.get("cpu","")); cpu=0
            if pct is not None and ct is not None:
                td=ct-pct; idl=ci-pci
                if td>0: cpu=max(0,min(100,(1-idl/td)*100))
            pct,pci=ct,ci
            iface=v.get("uplink",""); rx=p_int(v,"rx"); tx=p_int(v,"tx"); nowm=time.monotonic(); down=upv=0
            if prx is not None and pif==iface:
                dr,dt=rx-prx,tx-ptx
                if dr>=0: pend_rx+=dr
                if dt>=0: pend_tx+=dt
                if ptime is not None:
                    e=nowm-ptime
                    if e>0:
                        if dr>=0: down=dr*8/e/1_000_000
                        if dt>=0: upv=dt*8/e/1_000_000
            prx,ptx,pif,ptime=rx,tx,iface,nowm
            cur={"temp":round(temp,1),"rpm":p_int(v,"rpm"),"pwm":p_int(v,"pwm"),"pwm_percent":round(p_int(v,"pwm")/255*100,1),"cool":p_int(v,"cool"),"target":p_float(v,"target"),"warn":p_float(v,"warn"),"load":p_float(v,"load"),"cpu_percent":round(cpu,1),"memory_percent":round(mem,1),"uptime":p_int(v,"uptime"),"overlay_use":p_float(v,"overlay_use"),"fanservice":v.get("fanservice","unknown"),"uplink":iface,"down_mbps":round(down,3),"up_mbps":round(upv,3)}
            with state_lock: fast.clear(); fast.update(cur); health["fast_ok"]=time.time(); health["fast_err"]=""
            now=time.time()
            if now-last_db>=DB_SAMPLE_INTERVAL:
                try:
                    daily_add(pend_rx,pend_tx); pend_rx=pend_tx=0; meta_set("last_uplink",iface); meta_set("last_rx",rx); meta_set("last_tx",tx); s=snapshot()
                    with db_lock:
                        with db: db.execute("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",(now,s.get("temp"),s.get("rpm"),s.get("cpu_percent"),s.get("memory_percent"),s.get("down_mbps"),s.get("up_mbps"),s.get("uplink_signal"),s.get("uplink_noise"),s.get("uplink_snr"),s.get("uplink_bitrate_num"),s.get("internet_ms"),s.get("internet_loss"),s.get("wifi_clients"),s.get("overlay_use")))
                    r,t,c=daily_get()
                    with state_lock: runtime.update({"today_rx_bytes":r,"today_tx_bytes":t,"today_reconnects":c}); health["db_err"]=""
                    last_db=now
                except Exception as e:
                    with state_lock: health["db_err"]=str(e)
            if now-last_clean>=3600:
                with db_lock:
                    with db: db.execute("DELETE FROM samples WHERE ts<?",(now-RETENTION_DAYS*86400,))
                last_clean=now
        except Exception as e:
            with state_lock: health["fast_err"]=str(e)
        time.sleep(max(.25,FAST_INTERVAL-(time.monotonic()-started)))

def slow_loop():
    prev = meta_get("uplink_connected","")
    while True:
        started=time.monotonic()
        try:
            v=ssh(SLOW_CMD,12); cur=dict(v)
            for k in ("wifi_clients","clients_wlan0","clients_wlan01","clients_wlan1","system_dns_ok","magicdns_ok","uplink_connected"): cur[k]=p_int(cur,k)
            cur["uplink_signal"]=p_opt(cur,"uplink_signal"); cur["uplink_noise"]=p_opt(cur,"uplink_noise"); cur["uplink_bitrate_num"]=p_opt(cur,"uplink_bitrate")
            cur["uplink_snr"]=round(cur["uplink_signal"]-cur["uplink_noise"],1) if cur["uplink_signal"] is not None and cur["uplink_noise"] is not None else None; cur["clients"]=parse_clients(v)
            ch=v.get("config_hash","")
            if ch:
                old=meta_get("config_hash"); base=meta_get("config_baseline_at"); changed=meta_get("config_changed_at")
                if not old:
                    base=str(time.time()); meta_set("config_hash",ch); meta_set("config_baseline_at",base)
                elif old!=ch:
                    changed=str(time.time()); meta_set("config_hash",ch); meta_set("config_changed_at",changed)
                with state_lock: runtime["config_baseline_at"]=float(base) if base else None; runtime["config_changed_at"]=float(changed) if changed else None
            conn=str(cur["uplink_connected"])
            if prev=="0" and conn=="1":
                daily_add(reconnects=1); r,t,c=daily_get()
                with state_lock: runtime.update({"today_rx_bytes":r,"today_tx_bytes":t,"today_reconnects":c})
            prev=conn; meta_set("uplink_connected",conn)
            with state_lock: slow.clear(); slow.update(cur); health["slow_ok"]=time.time(); health["slow_err"]=""
        except Exception as e:
            with state_lock: health["slow_err"]=str(e)
        time.sleep(max(1,SLOW_INTERVAL-(time.monotonic()-started)))

def diag_loop():
    warn_streak = critical_streak = offline_streak = 0
    while True:
        started=time.monotonic()
        try:
            v=ssh(DIAG_CMD,12); cur={"default_route_ok":p_int(v,"default_route_ok"),"uplink_present":p_int(v,"uplink_present"),"gateway_loss":p_opt(v,"gateway_loss"),"gateway_ms":p_opt(v,"gateway_ms"),"internet_loss":p_opt(v,"internet_loss"),"internet_ms":p_opt(v,"internet_ms")}
            loss=cur.get("internet_loss")
            warn_streak = warn_streak + 1 if loss is not None and loss >= 20 else 0
            critical_streak = critical_streak + 1 if loss is not None and loss >= 50 else 0
            offline_streak = offline_streak + 1 if loss is not None and loss >= 100 else 0
            cur.update({"loss_warn_streak":warn_streak,"loss_critical_streak":critical_streak,"loss_offline_streak":offline_streak})
            with state_lock: diag.clear(); diag.update(cur); health["diag_ok"]=time.time(); health["diag_err"]=""
        except Exception as e:
            with state_lock: health["diag_err"]=str(e)
        time.sleep(max(1,DIAG_INTERVAL-(time.monotonic()-started)))

def history(range_name):
    seconds={"30m":1800,"1h":3600,"24h":86400,"7d":604800,"30d":2592000}.get(range_name,1800); cutoff=time.time()-seconds
    with db_lock: rows=db.execute("SELECT ts,temp,rpm,cpu,memory,down,up,signal,noise,snr,link,internet_ms,internet_loss,clients,storage FROM samples WHERE ts>=? ORDER BY ts",(cutoff,)).fetchall()
    if len(rows)>1000: rows=rows[::math.ceil(len(rows)/1000)]
    fmt="%m/%d %H:%M" if seconds>86400 else "%H:%M"
    return {"ok":True,"range":range_name,"history":[{"ts":r[0],"label":datetime.fromtimestamp(r[0]).strftime(fmt),"temp":r[1],"rpm":r[2],"cpu_percent":r[3],"memory_percent":r[4],"down_mbps":r[5],"up_mbps":r[6],"signal":r[7],"noise":r[8],"snr":r[9],"link_rate":r[10],"internet_ms":r[11],"internet_loss":r[12],"wifi_clients":r[13],"storage_percent":r[14]} for r in rows]}

class Handler(BaseHTTPRequestHandler):
    def js(self,p,status=200):
        b=json.dumps(p,separators=(",",":")).encode(); self.send_response(status); self.send_header("Content-Type","application/json"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        u=urlparse(self.path)
        if u.path=="/api/status": self.js(snapshot()); return
        if u.path=="/api/history": self.js(history(parse_qs(u.query).get("range",["30m"])[0])); return
        if u.path in ("/","/index.html"):
            b=HTML.encode(); self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8"); self.send_header("Cache-Control","no-store"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b); return
        self.send_error(404)
    def log_message(self,format,*args): return

def main():
    if not MAGICDNS_HOST or MAGICDNS_HOST == "your-router.your-tailnet.ts.net":
        raise SystemExit("Set SLATE7_MAGICDNS_HOST to the actual router Tailscale DNS name.")
    init_db(); base=meta_get("config_baseline_at"); changed=meta_get("config_changed_at"); r,t,c=daily_get()
    with state_lock: runtime.update({"config_baseline_at":float(base) if base else None,"config_changed_at":float(changed) if changed else None,"today_rx_bytes":r,"today_tx_bytes":t,"today_reconnects":c})
    for f in (fast_loop,slow_loop,diag_loop): threading.Thread(target=f,daemon=True).start()
    print(f"Slate 7 dashboard v3 running at http://{HOST}:{PORT}")
    ThreadingHTTPServer((HOST,PORT),Handler).serve_forever()

if __name__=="__main__": main()
