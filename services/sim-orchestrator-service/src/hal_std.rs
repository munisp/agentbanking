/// Standard-library (Linux / Android) HAL implementations.
///
/// These are the production hardware bindings for POS terminals that run the
/// orchestrator as a Linux/Android daemon (PAX A920, Sunmi P2, Telpo TPS900):
///
/// - `SerialUartHal` — AT command channel over the modem's UART
///   (e.g. /dev/ttyUSB2 on Quectel EC25 modules), 115200 8N1.
/// - `SysfsGpioHal`  — SIM mux select lines via /sys/class/gpio.
/// - `StdTimerHal`   — monotonic clock + thread sleep.
///
/// Only compiled with the `std` feature.

use crate::hal::{GpioHal, HalError, TimerHal, UartHal};
use std::io::{Read, Write};
use std::time::Instant;

// ── Timer ─────────────────────────────────────────────────────────────────────

pub struct StdTimerHal {
    epoch: Instant,
}

impl StdTimerHal {
    pub fn new() -> Self {
        StdTimerHal { epoch: Instant::now() }
    }
}

impl Default for StdTimerHal {
    fn default() -> Self {
        Self::new()
    }
}

impl TimerHal for StdTimerHal {
    fn now_ms(&self) -> u64 {
        self.epoch.elapsed().as_millis() as u64
    }

    fn delay_ms(&self, ms: u32) {
        std::thread::sleep(std::time::Duration::from_millis(ms as u64));
    }
}

// ── Serial UART ───────────────────────────────────────────────────────────────

/// AT command channel over a real serial port (e.g. /dev/ttyUSB2 on Quectel
/// EC25 modems), configured 115200 8N1 raw mode via termios.
/// Non-blocking: read returns Ok(0) when no bytes are available; the AT
/// driver implements its own deadline loop on top.
pub struct SerialUartHal {
    file: std::fs::File,
}

impl SerialUartHal {
    pub fn open(path: &str) -> Result<Self, HalError> {
        use std::os::unix::io::AsRawFd;

        let file = std::fs::OpenOptions::new()
            .read(true)
            .write(true)
            .open(path)
            .map_err(|e| {
                log::error!("Failed to open modem UART {}: {}", path, e);
                HalError::Fault
            })?;

        let fd = file.as_raw_fd();
        unsafe {
            let mut term: libc::termios = std::mem::zeroed();
            if libc::tcgetattr(fd, &mut term) != 0 {
                log::error!("tcgetattr failed on {}", path);
                return Err(HalError::Fault);
            }
            // Raw mode, 115200 baud, 8N1, no flow control
            libc::cfmakeraw(&mut term);
            term.c_cflag &= !libc::CSIZE;
            term.c_cflag |= libc::CS8 | libc::CREAD | libc::CLOCAL;
            term.c_cflag &= !(libc::PARENB | libc::CSTOPB | libc::CRTSCTS);
            term.c_cc[libc::VMIN] = 0;   // non-blocking read
            term.c_cc[libc::VTIME] = 1;  // 100ms inter-byte timeout
            if libc::cfsetispeed(&mut term, libc::B115200) != 0
                || libc::cfsetospeed(&mut term, libc::B115200) != 0
                || libc::tcsetattr(fd, libc::TCSANOW, &term) != 0
            {
                log::error!("termios configuration failed on {}", path);
                return Err(HalError::Fault);
            }
        }
        log::info!("Modem UART {} open (115200 8N1 raw)", path);
        Ok(SerialUartHal { file })
    }
}

impl UartHal for SerialUartHal {
    fn write(&mut self, data: &[u8]) -> Result<(), HalError> {
        self.file.write_all(data).map_err(|_| HalError::UartTxFull)
    }

    fn read(&mut self, buf: &mut [u8]) -> Result<usize, HalError> {
        match self.file.read(buf) {
            Ok(n) => Ok(n),
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock
                || e.kind() == std::io::ErrorKind::TimedOut => Ok(0),
            Err(_) => Err(HalError::UartFraming),
        }
    }

    fn flush(&mut self) -> Result<(), HalError> {
        self.file.flush().map_err(|_| HalError::UartTxFull)
    }
}

// ── sysfs GPIO ────────────────────────────────────────────────────────────────

/// SIM mux select lines via the Linux sysfs GPIO interface.
/// Pin numbers are the logical kernel GPIO numbers for the board
/// (pass the values from the terminal's schematic via Config).
pub struct SysfsGpioHal {
    pins: Vec<u8>,
}

impl SysfsGpioHal {
    /// Create and export the given pins as outputs.
    pub fn new(pins: &[u8]) -> Result<Self, HalError> {
        let hal = SysfsGpioHal { pins: pins.to_vec() };
        for &pin in pins {
            hal.export(pin)?;
            hal.set_direction(pin, "out")?;
        }
        Ok(hal)
    }

    fn export(&self, pin: u8) -> Result<(), HalError> {
        let val_path = format!("/sys/class/gpio/gpio{}/value", pin);
        if std::path::Path::new(&val_path).exists() {
            return Ok(()); // already exported
        }
        std::fs::write("/sys/class/gpio/export", pin.to_string())
            .map_err(|e| {
                log::error!("GPIO export pin {} failed: {}", pin, e);
                HalError::GpioConfig
            })
    }

    fn set_direction(&self, pin: u8, dir: &str) -> Result<(), HalError> {
        std::fs::write(format!("/sys/class/gpio/gpio{}/direction", pin), dir)
            .map_err(|_| HalError::GpioConfig)
    }
}

impl GpioHal for SysfsGpioHal {
    fn set_pin(&mut self, pin: u8, high: bool) -> Result<(), HalError> {
        if !self.pins.contains(&pin) {
            return Err(HalError::GpioConfig);
        }
        std::fs::write(
            format!("/sys/class/gpio/gpio{}/value", pin),
            if high { "1" } else { "0" },
        )
        .map_err(|_| HalError::GpioConfig)
    }

    fn get_pin(&self, pin: u8) -> Result<bool, HalError> {
        let v = std::fs::read_to_string(format!("/sys/class/gpio/gpio{}/value", pin))
            .map_err(|_| HalError::GpioConfig)?;
        Ok(v.trim() == "1")
    }
}

// ── Null GPIO ─────────────────────────────────────────────────────────────────

/// No-op GPIO used when sysfs GPIO is unavailable (emulators, containers,
/// boards where the mux is firmware-controlled). Probing still runs live over
/// the real UART; mux line changes are logged instead of driven. Explicitly
/// NOT silent: activation logs at warn level so operators know the physical
/// mux is not being driven.
pub struct NullGpioHal {
    pins: std::collections::HashMap<u8, bool>,
}

impl NullGpioHal {
    pub fn new() -> Self {
        log::warn!("GPIO unavailable — NullGpioHal active: mux select lines will NOT be driven (firmware-controlled mux assumed)");
        NullGpioHal { pins: std::collections::HashMap::new() }
    }
}

impl Default for NullGpioHal {
    fn default() -> Self {
        Self::new()
    }
}

impl GpioHal for NullGpioHal {
    fn set_pin(&mut self, pin: u8, high: bool) -> Result<(), HalError> {
        log::debug!("NullGpio: pin {} -> {}", pin, high);
        self.pins.insert(pin, high);
        Ok(())
    }

    fn get_pin(&self, pin: u8) -> Result<bool, HalError> {
        Ok(self.pins.get(&pin).copied().unwrap_or(false))
    }
}

/// Allow boxed GPIO implementations (sysfs vs null fallback) behind one type.
impl GpioHal for Box<dyn GpioHal + Send> {
    fn set_pin(&mut self, pin: u8, high: bool) -> Result<(), HalError> {
        (**self).set_pin(pin, high)
    }
    fn get_pin(&self, pin: u8) -> Result<bool, HalError> {
        (**self).get_pin(pin)
    }
}
