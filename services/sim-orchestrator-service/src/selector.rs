/// Hysteresis-aware interface selector.
///
/// Raw `select_best_conn()` returns the best interface *right now*. Acting on
/// that directly causes carrier flapping: in marginal signal areas two SIMs
/// trade the top score every probe cycle, and each switch costs the modem a
/// settle + re-registration window (dropping connectivity entirely).
///
/// This selector only commits a switch when ALL of the following hold:
///   1. Margin   — the challenger's score beats the incumbent's by at least
///                 `margin_pct` percent (default 10%).
///   2. Confirm  — the same challenger has won for `confirm_cycles`
///                 consecutive probe cycles (default 3).
///   3. Dwell    — at least `min_dwell_secs` since the last committed switch
///                 (default 300s).
///
/// Emergency in-transaction failovers bypass this selector entirely (they are
/// driven by the watchdog), and the watchdog resets this selector afterwards.

use crate::conn::ConnInterface;

/// Default minimum score margin (percent) a challenger must beat the incumbent by.
pub const DEFAULT_MARGIN_PCT: u16 = 10;
/// Default consecutive confirmation cycles before switching.
pub const DEFAULT_CONFIRM_CYCLES: u8 = 3;
/// Default minimum dwell time between switches (seconds).
pub const DEFAULT_MIN_DWELL_SECS: u64 = 300;

#[derive(Debug, Clone)]
pub struct HysteresisSelector {
    /// The currently committed interface.
    pub current: ConnInterface,
    /// The challenger currently accumulating confirmation wins.
    challenger: ConnInterface,
    /// Consecutive cycles the current challenger has satisfied the margin.
    challenger_wins: u8,
    /// Unix timestamp of the last committed switch (0 = never).
    last_switch_unix: u64,
    /// Score margin required (percent).
    margin_pct: u16,
    /// Confirmation cycles required.
    confirm_cycles: u8,
    /// Minimum dwell between switches (seconds).
    min_dwell_secs: u64,
}

impl HysteresisSelector {
    pub fn new(initial: ConnInterface) -> Self {
        HysteresisSelector {
            current: initial,
            challenger: ConnInterface::None,
            challenger_wins: 0,
            last_switch_unix: 0,
            margin_pct: DEFAULT_MARGIN_PCT,
            confirm_cycles: DEFAULT_CONFIRM_CYCLES,
            min_dwell_secs: DEFAULT_MIN_DWELL_SECS,
        }
    }

    pub fn with_tuning(mut self, margin_pct: u16, confirm_cycles: u8, min_dwell_secs: u64) -> Self {
        self.margin_pct = margin_pct;
        self.confirm_cycles = confirm_cycles.max(1);
        self.min_dwell_secs = min_dwell_secs;
        self
    }

    /// Evaluate one probe cycle.
    ///
    /// - `candidate`: this cycle's raw winner from `select_best_conn()`
    /// - `candidate_score`: the candidate's score
    /// - `incumbent_score`: the current interface's score this cycle
    /// - `now_unix`: current time in seconds
    ///
    /// Returns `true` when a switch to `candidate` should be committed.
    /// When it returns true, `self.current` has already been updated.
    pub fn evaluate(
        &mut self,
        candidate: ConnInterface,
        candidate_score: u16,
        incumbent_score: u16,
        now_unix: u64,
    ) -> bool {
        if candidate == self.current || candidate.is_none() {
            self.challenger = ConnInterface::None;
            self.challenger_wins = 0;
            return false;
        }

        // Margin gate: challenger must beat incumbent by margin_pct
        let required = (incumbent_score as u32) * (100 + self.margin_pct as u32) / 100;
        if (candidate_score as u32) < required || candidate_score == 0 {
            self.challenger = ConnInterface::None;
            self.challenger_wins = 0;
            return false;
        }

        // Confirmation gate
        if self.challenger == candidate {
            self.challenger_wins = self.challenger_wins.saturating_add(1);
        } else {
            self.challenger = candidate;
            self.challenger_wins = 1;
        }
        if self.challenger_wins < self.confirm_cycles {
            return false;
        }

        // Dwell gate
        if self.last_switch_unix != 0
            && now_unix.saturating_sub(self.last_switch_unix) < self.min_dwell_secs
        {
            return false;
        }

        // Commit the switch
        self.current = candidate;
        self.last_switch_unix = now_unix;
        self.challenger = ConnInterface::None;
        self.challenger_wins = 0;
        true
    }

    /// Force the committed interface (e.g. after a watchdog emergency switch),
    /// resetting challenger state so the hysteresis window restarts cleanly.
    /// A real switch occurred, so the dwell timer restarts.
    pub fn force_current(&mut self, iface: ConnInterface, now_unix: u64) {
        self.current = iface;
        self.challenger = ConnInterface::None;
        self.challenger_wins = 0;
        self.last_switch_unix = now_unix;
    }

    /// Roll back a committed switch that was NOT actuated (e.g. deferred
    /// because a transaction is in flight). Challenger state is cleared but
    /// the dwell timer is untouched — no physical switch occurred.
    pub fn revert(&mut self, iface: ConnInterface) {
        self.current = iface;
        self.challenger = ConnInterface::None;
        self.challenger_wins = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::probe::SimSlot;

    fn sel() -> HysteresisSelector {
        HysteresisSelector::new(ConnInterface::Sim(SimSlot::Phys1))
    }

    #[test]
    fn no_switch_when_candidate_is_current() {
        let mut s = sel();
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys1), 900, 500, 1000));
    }

    #[test]
    fn no_switch_without_margin() {
        let mut s = sel();
        // Challenger 850 vs incumbent 800 — only 6% better, below 10% margin
        for i in 0..5 {
            assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 850, 800, 1000 + i * 30));
        }
    }

    #[test]
    fn no_switch_before_confirmation_cycles() {
        let mut s = sel();
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1000));
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1030));
    }

    #[test]
    fn switches_after_margin_and_confirmations() {
        let mut s = sel().with_tuning(10, 3, 300);
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1000));
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1030));
        assert!(s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1060));
        assert_eq!(s.current, ConnInterface::Sim(SimSlot::Phys2));
    }

    #[test]
    fn challenger_resets_when_it_changes() {
        let mut s = sel().with_tuning(10, 3, 300);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1000);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1030);
        // Different challenger appears — win count must restart
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::ESim1), 950, 500, 1060));
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::ESim1), 950, 500, 1090));
        assert!(s.evaluate(ConnInterface::Sim(SimSlot::ESim1), 950, 500, 1120));
    }

    #[test]
    fn dwell_blocks_immediate_reversal() {
        let mut s = sel().with_tuning(10, 3, 300);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1000);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1030);
        assert!(s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1060));
        // Phys1 immediately wins again by margin — dwell must block it
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys1), 950, 500, 1090));
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys1), 950, 500, 1120));
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys1), 950, 500, 1150));
        // After dwell expires (1060 + 300 = 1360), reversal is allowed
        assert!(s.evaluate(ConnInterface::Sim(SimSlot::Phys1), 950, 500, 1400));
    }

    #[test]
    fn zero_score_candidate_never_selected() {
        let mut s = sel().with_tuning(10, 3, 300);
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 0, 500, 1000));
    }

    #[test]
    fn first_switch_not_blocked_by_dwell() {
        // last_switch_unix = 0 (never switched) — dwell must not block the first switch
        let mut s = sel().with_tuning(10, 3, 300);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 100);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 130);
        assert!(s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 160));
    }

    #[test]
    fn force_current_resets_challenger() {
        let mut s = sel().with_tuning(10, 3, 300);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1000);
        s.evaluate(ConnInterface::Sim(SimSlot::Phys2), 950, 500, 1030);
        s.force_current(ConnInterface::Sim(SimSlot::Phys2), 1060);
        assert_eq!(s.current, ConnInterface::Sim(SimSlot::Phys2));
        // Challenger history wiped — needs full 3 confirmations again
        assert!(!s.evaluate(ConnInterface::Sim(SimSlot::Phys1), 950, 500, 1400));
    }
}
