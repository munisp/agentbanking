/// WiFi connectivity module for the 54agent SIM Orchestrator.
///
/// Adds WiFi as a first-class connectivity interface alongside the 4 SIM slots.
/// When WiFi is available and strong, it is preferred over cellular because:
///   - Lower latency (typically < 10ms vs 50–200ms for 4G)
///   - No per-MB data cost (important for high-volume transaction logs)
///   - Higher throughput for OTA updates
///
/// The WiFi interface participates in the unified `ConnInterface` selection
/// via `select_best_conn()` in `scorer.rs`. It receives a priority bonus of
/// +200 points when RSSI > -65 dBm, making it preferred over cellular by
/// default when signal is strong. This bonus drops to 0 when RSSI < -80 dBm.

use crate::hal::WifiHal;
use heapless::String;
use serde::{Deserialize, Serialize};

/// WiFi security protocol (informational, does not affect scoring).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum WifiSecurity {
    Open,
    Wpa2Personal,
    Wpa2Enterprise,
    Wpa3,
    Unknown,
}

/// Per-WiFi-interface measurement from a single probe cycle.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct WifiReading {
    /// SSID of the connected AP (max 32 chars). Empty if not connected.
    pub ssid: String<32>,

    /// BSSID of the connected AP as a hex string (e.g. "AA:BB:CC:DD:EE:FF").
    pub bssid: String<18>,

    /// RSSI in dBm (negative, e.g. -65). 0 if not connected.
    pub rssi_dbm: i16,

    /// WiFi channel number (1–14 for 2.4GHz, 36–165 for 5GHz). 0 if unknown.
    pub channel: u8,

    /// Round-trip latency to default gateway in milliseconds.
    /// 0xFFFF if ping failed or not connected.
    pub gateway_latency_ms: u16,

    /// IPv4 address as a u32 (big-endian). 0 if not connected.
    pub ip_address: u32,

    /// Whether the WiFi interface is connected to an AP.
    pub connected: bool,

    /// Computed score (0–1200, includes priority bonus). Set by scorer.
    pub score: u16,

    /// Whether this interface was selected as the active interface.
    pub selected: bool,
}

impl WifiReading {
    /// Create a "not connected" WiFi reading (all zeros, score = 0).
    pub fn disconnected() -> Self {
        WifiReading {
            ssid: String::new(),
            bssid: String::new(),
            rssi_dbm: 0,
            channel: 0,
            gateway_latency_ms: 0xFFFF,
            ip_address: 0,
            connected: false,
            score: 0,
            selected: false,
        }
    }

    /// Return signal quality as a human-readable label.
    pub fn signal_quality(&self) -> &'static str {
        if !self.connected { return "disconnected"; }
        match self.rssi_dbm {
            i16::MIN..=-80 => "poor",
            -79..=-70 => "fair",
            -69..=-60 => "good",
            -59..=-50 => "very good",
            _ => "excellent",
        }
    }

    /// Return the frequency band based on channel number.
    pub fn band(&self) -> &'static str {
        match self.channel {
            1..=14 => "2.4GHz",
            36..=165 => "5GHz",
            _ => "unknown",
        }
    }
}

/// Probe the WiFi interface using the provided HAL implementation.
///
/// Returns a `WifiReading` with all metrics populated.
/// If the WiFi interface is not connected, returns `WifiReading::disconnected()`.
pub fn probe_wifi<W: WifiHal>(hal: &mut W) -> WifiReading {
    if !hal.is_connected() {
        return WifiReading::disconnected();
    }

    let ssid = hal.ssid().unwrap_or_else(|_| String::new());
    let bssid_bytes = hal.bssid().unwrap_or([0u8; 6]);
    let rssi_dbm = hal.rssi_dbm().unwrap_or(-100);
    let channel = hal.channel().unwrap_or(0);
    let gateway_latency_ms = hal.gateway_latency_ms();
    let ip_address = hal.ip_address();

    // Format BSSID as hex string
    let mut bssid: String<18> = String::new();
    let _ = core::fmt::write(
        &mut bssid,
        format_args!(
            "{:02X}:{:02X}:{:02X}:{:02X}:{:02X}:{:02X}",
            bssid_bytes[0], bssid_bytes[1], bssid_bytes[2],
            bssid_bytes[3], bssid_bytes[4], bssid_bytes[5]
        ),
    );

    WifiReading {
        ssid,
        bssid,
        rssi_dbm,
        channel,
        gateway_latency_ms,
        ip_address,
        connected: true,
        score: 0, // set by scorer
        selected: false,
    }
}

/// Simulate a WiFi probe cycle for testing / simulation mode.
/// Returns a reading with realistic values for a typical office WiFi.
#[cfg(feature = "std")]
/// Real WiFi probe for Linux/Android (std only).
///
/// Reads live interface state — no simulation:
///   - interface + RSSI: /proc/net/wireless (kernel-reported dBm)
///   - default gateway:  /proc/net/route (destination 00000000)
///   - gateway latency:  ping -c1 -W1 <gateway>, parses time=
///   - SSID:             `iwgetid -r` if available (empty string otherwise)
///
/// Returns WifiReading::disconnected() when no wireless interface exists or
/// reports no link. Never fabricates values: any metric that cannot be
/// measured takes its "unknown" sentinel (connected=false, latency=0xFFFF).
#[cfg(feature = "std")]
pub fn probe_wifi_real() -> WifiReading {
    // 1. Find a wireless interface and its RSSI from /proc/net/wireless.
    // Format per line: "wlan0: 0000   55.  -55.  -256  ..."
    let wireless = std::fs::read_to_string("/proc/net/wireless").unwrap_or_default();
    let mut iface: Option<std::string::String> = None;
    let mut rssi_dbm: i16 = 0;
    for line in wireless.lines().skip(2) {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        if let Some((name, rest)) = line.split_once(':') {
            let fields: Vec<&str> = rest.split_whitespace().collect();
            if let Some(level) = fields.get(2) {
                let level_str = level.trim_end_matches('.');
                if let Ok(lvl) = level_str.parse::<i16>() {
                    iface = Some(name.trim().to_string());
                    rssi_dbm = lvl;
                    break;
                }
            }
        }
    }

    let Some(_iface_name) = iface else {
        return WifiReading::disconnected();
    };

    // 2. Default gateway from /proc/net/route (hex, little-endian).
    let mut gateway: Option<[u8; 4]> = None;
    if let Ok(routes) = std::fs::read_to_string("/proc/net/route") {
        for line in routes.lines().skip(1) {
            let fields: Vec<&str> = line.split_whitespace().collect();
            if fields.get(1) == Some(&"00000000") {
                if let Some(gw_hex) = fields.get(2) {
                    if let Ok(gw) = u32::from_str_radix(gw_hex, 16) {
                        gateway = Some(gw.to_le_bytes());
                        break;
                    }
                }
            }
        }
    }

    // 3. Gateway latency via one ping (1s timeout). Unmeasurable = 0xFFFF.
    let gateway_latency_ms: u16 = match gateway {
        Some(gw) => {
            let gw_str = format!("{}.{}.{}.{}", gw[0], gw[1], gw[2], gw[3]);
            std::process::Command::new("ping")
                .args(["-c", "1", "-W", "1", &gw_str])
                .output()
                .ok()
                .and_then(|out| {
                    let stdout = std::string::String::from_utf8_lossy(&out.stdout).into_owned();
                    stdout.split("time=").nth(1)
                        .and_then(|s| s.split_whitespace().next())
                        .and_then(|s| s.parse::<f64>().ok())
                        .map(|ms| ms as u16)
                })
                .unwrap_or(0xFFFF)
        }
        None => 0xFFFF,
    };

    // 4. SSID via iwgetid (empty if unavailable — not fabricated).
    let ssid = std::process::Command::new("iwgetid")
        .arg("-r")
        .output()
        .ok()
        .map(|o| std::string::String::from_utf8_lossy(&o.stdout).trim().to_string())
        .unwrap_or_default();

    WifiReading {
        ssid: String::try_from(ssid.as_str()).unwrap_or_default(),
        bssid: String::new(), // not available without nl80211; left empty, not faked
        rssi_dbm,
        channel: 0,
        gateway_latency_ms,
        ip_address: 0,
        connected: true,
        score: 0,
        selected: false,
    }
}

pub fn simulate_wifi_probe(connected: bool) -> WifiReading {
    if !connected {
        return WifiReading::disconnected();
    }
    let mut r = WifiReading {
        ssid: String::try_from("54agent-Office-5G").unwrap_or_default(),
        bssid: String::try_from("AA:BB:CC:DD:EE:FF").unwrap_or_default(),
        rssi_dbm: -58,
        channel: 36,
        gateway_latency_ms: 8,
        ip_address: u32::from_be_bytes([192, 168, 1, 100]),
        connected: true,
        score: 0,
        selected: false,
    };
    r.score = 0; // will be set by scorer
    r
}
