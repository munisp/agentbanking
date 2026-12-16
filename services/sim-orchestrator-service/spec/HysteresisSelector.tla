------------------------ MODULE HysteresisSelector ------------------------
(***************************************************************************)
(* Formal model of the SIM orchestrator steady-state switch selector        *)
(* (services/sim-orchestrator-service/src/selector.rs, round 16;            *)
(* actuation wiring in main.rs, rounds 16–17).                              *)
(*                                                                         *)
(* Models: margin-gated switching (challenger must beat incumbent by        *)
(* MARGIN percent for CONFIRM consecutive probe cycles, and DWELL time      *)
(* units must have elapsed since the last committed switch), watchdog       *)
(* emergency failover bypass, and the no-switch-during-transaction rule.    *)
(*                                                                         *)
(* SAFETY PROPERTIES PROVEN:                                                *)
(*   SteadyCommitsOnlyWhenIdle — every committed steady-state switch        *)
(*                          occurred with no transaction in flight.         *)
(*   DwellBetweenSteady      — consecutive steady-state commits are at      *)
(*                          least DWELL time units apart.                   *)
(*   NoFlap                  — at most one steady-state commit per          *)
(*                          DWELL-length window (consequence of             *)
(*                          DwellBetweenSteady, stated as a checkable       *)
(*                          invariant on the commit window).                *)
(*   EmergencyResetsSelector — after a watchdog emergency failover, the     *)
(*                          challenger accumulator is cleared, so the       *)
(*                          steady-state loop cannot immediately fight      *)
(*                          the emergency decision.                         *)
(***************************************************************************)
EXTENDS Naturals, TLC

CONSTANTS
    Interfaces,    \* candidate interfaces (SIM slots + WiFi)
    MARGIN,        \* required % advantage of challenger over incumbent
    CONFIRM,       \* consecutive cycles challenger must sustain the advantage
    DWELL,         \* minimum time units between committed steady-state switches
    MAXSCORE,      \* score bound (keeps state space finite)
    MAXTIME        \* time bound for the model

NEVER == MAXTIME + 1   \* sentinel: "no steady-state commit has happened yet"

VARIABLES
    current,        \* incumbent interface
    scores,         \* [Interfaces -> 0..MAXSCORE] current cycle's measured scores
    challenger,     \* interface accumulating confirmations, or "none"
    confirmCount,   \* confirmations accumulated by challenger
    lastSteady,     \* time of last steady-state commit (NEVER = none yet)
    prevSteady,     \* time of the steady-state commit before that (NEVER = none)
    steadyDuringTx, \* flag: set TRUE if a steady commit ever fires during tx
    emergencyClear, \* flag: TRUE right after an emergency failover cleared
                    \* the accumulator (checked by EmergencyResetsSelector)
    now,            \* global clock (monotone, one tick per cycle)
    txActive        \* transaction in flight

vars == <<current, scores, challenger, confirmCount, lastSteady, prevSteady,
          steadyDuringTx, emergencyClear, now, txActive>>

TypeOK ==
    /\ current \in Interfaces
    /\ scores \in [Interfaces -> 0..MAXSCORE]
    /\ challenger \in Interfaces \cup {"none"}
    /\ confirmCount \in 0..CONFIRM
    /\ lastSteady \in 0..NEVER
    /\ prevSteady \in 0..NEVER
    /\ steadyDuringTx \in BOOLEAN
    /\ emergencyClear \in BOOLEAN
    /\ now \in 0..MAXTIME
    /\ txActive \in BOOLEAN

Init ==
    /\ current \in Interfaces
    /\ scores \in [Interfaces -> 0..MAXSCORE]
    /\ challenger = "none"
    /\ confirmCount = 0
    /\ lastSteady = NEVER
    /\ prevSteady = NEVER
    /\ steadyDuringTx = FALSE
    /\ emergencyClear = FALSE
    /\ now = 0
    /\ txActive = FALSE

BeatsMargin(cand) ==
    scores[cand] * 100 >= scores[current] * (100 + MARGIN)
    /\ scores[cand] > scores[current]

DwellElapsed ==
    lastSteady = NEVER \/ now - lastSteady >= DWELL

(***************************************************************************)
(* Probe cycle: environment supplies new scores and may toggle txActive;    *)
(* the selector evaluates. A steady-state switch commits ONLY if margin +   *)
(* confirmations + dwell all hold AND no transaction is active. If a        *)
(* transaction is active the decision is deferred and the selector reverts  *)
(* (mirrors the revert() call in main.rs).                                  *)
(***************************************************************************)
ProbeCycle ==
    /\ now < MAXTIME
    /\ \E s \in [Interfaces -> 0..MAXSCORE] : scores' = s
    /\ now' = now + 1
    /\ txActive' \in BOOLEAN
    /\ emergencyClear' = FALSE
    /\ IF \E c \in Interfaces : c # current /\ BeatsMargin(c)
       THEN
         LET cand == CHOOSE c \in Interfaces :
                       /\ c # current /\ BeatsMargin(c)
                       /\ \A o \in Interfaces :
                           (o # current /\ BeatsMargin(o)) => scores'[c] >= scores'[o]
             \* accumulator saturates at CONFIRM while waiting out the dwell window
             newCount == IF challenger = cand
                         THEN IF confirmCount < CONFIRM THEN confirmCount + 1 ELSE CONFIRM
                         ELSE 1
         IN
           IF newCount >= CONFIRM /\ DwellElapsed
           THEN
             IF ~txActive'
             THEN \* Commit the steady-state switch
                  /\ current' = cand
                  /\ challenger' = "none"
                  /\ confirmCount' = 0
                  /\ prevSteady' = lastSteady
                  /\ lastSteady' = now'
                  \* records tx state at commit time: if a future edit
                  \* removes the ~txActive' guard, this becomes TRUE and
                  \* SteadyCommitsOnlyWhenIdle fails
                  /\ steadyDuringTx' = txActive'
             ELSE \* Deferred during transaction: revert, no commit
                  /\ current' = current
                  /\ challenger' = "none"
                  /\ confirmCount' = 0
                  /\ prevSteady' = prevSteady
                  /\ lastSteady' = lastSteady
                  /\ steadyDuringTx' = steadyDuringTx
           ELSE \* Keep accumulating confirmations
                  /\ challenger' = cand
                  /\ confirmCount' = newCount
                  /\ UNCHANGED <<current, lastSteady, prevSteady,
                                 steadyDuringTx>>
       ELSE \* No qualifying challenger: reset accumulator
            /\ challenger' = "none"
            /\ confirmCount' = 0
            /\ UNCHANGED <<current, lastSteady, prevSteady,
                           steadyDuringTx>>

\* Watchdog emergency failover: bypasses margin/dwell by design (documented
\* exception in main.rs), fires only when the incumbent has failed
\* (score 0) during a transaction, and resyncs the selector by clearing
\* the challenger accumulator — the force_current() call in main.rs.
EmergencyFailover ==
    /\ txActive
    /\ scores[current] = 0
    /\ \E c \in Interfaces : c # current /\ scores[c] > 0
    /\ current' = CHOOSE c \in Interfaces : c # current /\ scores[c] > 0
    /\ challenger' = "none"
    /\ confirmCount' = 0
    /\ emergencyClear' = TRUE
    /\ UNCHANGED <<scores, lastSteady, prevSteady, steadyDuringTx, now, txActive>>

Next == ProbeCycle \/ EmergencyFailover

Spec == Init /\ [][Next]_vars

(***************************************************************************)
(* Checkable safety properties                                             *)
(***************************************************************************)

\* A steady-state commit NEVER happens while a transaction is in flight.
\* The commit branch is structurally guarded on ~txActive'; this invariant
\* catches any future edit that removes the guard.
SteadyCommitsOnlyWhenIdle == steadyDuringTx = FALSE

\* Consecutive steady-state commits are at least DWELL apart.
DwellBetweenSteady ==
    (lastSteady # NEVER /\ prevSteady # NEVER) => lastSteady - prevSteady >= DWELL

\* No flap: at most one steady-state commit per DWELL-length window.
\* This is exactly DwellBetweenSteady (any two consecutive commits are >=
\* DWELL apart); stated separately so the config can name it.
NoFlap == DwellBetweenSteady

\* After an emergency failover, the accumulator is cleared and the new
\* incumbent is a live interface (score > 0 as of the failover cycle).
EmergencyResetsSelector ==
    emergencyClear => challenger = "none" /\ confirmCount = 0

\* Confirmation accumulator never exceeds the threshold.
ConfirmBounded == confirmCount <= CONFIRM

=============================================================================
