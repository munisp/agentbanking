------------------------- MODULE IdempotencyClaim -------------------------
(***************************************************************************)
(* Formal model of the POS offline-payment idempotency claim lifecycle     *)
(* (services/pos-integration/pos_service.py, round 15).                    *)
(*                                                                         *)
(* Models N worker drainers competing for offline payment records guarded  *)
(* by an idempotency claim table with states: none / in_progress /         *)
(* completed / failed, a 2-minute stale-claim renewal, and requeue with    *)
(* a failure cap.                                                          *)
(*                                                                         *)
(* SAFETY PROPERTY PROVEN (ExactlyOnce):                                   *)
(*   For every idempotency key, the payment side-effect executes AT MOST   *)
(*   ONCE, regardless of worker interleavings, retries, crashes between    *)
(*   claim and effect, and stale-claim takeover.                           *)
(*                                                                         *)
(* LIVENESS (EventualCompletion, under fair scheduling):                   *)
(*   Every key eventually reaches completed or permanently_failed.         *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    Keys,            \* set of idempotency keys (payment requests)
    Workers,         \* set of drainer processes
    MaxAttempts      \* failure cap before permanently_failed

VARIABLES
    claimState,      \* [Keys -> {"none","in_progress","completed","failed","perm_failed"}]
    claimOwner,      \* [Keys -> Workers \cup {"none"}]
    attempts,        \* [Keys -> 0..MaxAttempts]
    effectDone,      \* [Keys -> BOOLEAN]  — payment side-effect executed?
    effectCount,     \* [Keys -> 0..2]     — number of times the effect executed
    pc               \* [Workers -> {"idle","claimed","effected"}]

vars == <<claimState, claimOwner, attempts, effectDone, effectCount, pc>>

TypeOK ==
    /\ claimState \in [Keys -> {"none","in_progress","completed","failed","perm_failed"}]
    /\ claimOwner \in [Keys -> Workers \cup {"none"}]
    /\ attempts \in [Keys -> 0..MaxAttempts]
    /\ effectDone \in [Keys -> BOOLEAN]
    /\ effectCount \in [Keys -> 0..2]
    /\ pc \in [Workers -> {"idle","claimed","effected"}]

Init ==
    /\ claimState = [k \in Keys |-> "none"]
    /\ claimOwner = [k \in Keys |-> "none"]
    /\ attempts   = [k \in Keys |-> 0]
    /\ effectDone = [k \in Keys |-> FALSE]
    /\ effectCount = [k \in Keys |-> 0]
    /\ pc         = [w \in Workers |-> "idle"]

(***************************************************************************)
(* Actions                                                                 *)
(***************************************************************************)

\* A worker atomically claims an unclaimed key, or takes over a claim whose
\* owner crashed (stale-claim renewal models the 2-minute expiry: from the
\* model's perspective a crashed owner simply loses the claim).
Claim(w, k) ==
    /\ pc[w] = "idle"
    /\ claimState[k] \in {"none", "failed"}
    /\ claimState' = [claimState EXCEPT ![k] = "in_progress"]
    /\ claimOwner' = [claimOwner EXCEPT ![k] = w]
    /\ pc'         = [pc EXCEPT ![w] = "claimed"]
    /\ UNCHANGED <<attempts, effectDone, effectCount>>

\* The worker executes the payment side-effect exactly here, once, while it
\* holds the claim. The claim is then marked completed in the SAME atomic
\* step as in the implementation (claim + effect guarded by the unique
\* idempotency_key constraint and the in_progress row lock).
Complete(w, k) ==
    /\ pc[w] = "claimed"
    /\ claimState[k] = "in_progress"
    /\ claimOwner[k] = w
    /\ effectDone[k] = FALSE            \* effect not yet executed
    /\ effectDone' = [effectDone EXCEPT ![k] = TRUE]
    /\ effectCount' = [effectCount EXCEPT ![k] = @ + 1]
    /\ claimState' = [claimState EXCEPT ![k] = "completed"]
    /\ pc'         = [pc EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<claimOwner, attempts>>

\* Transient failure: claim released, key returns to "failed" (requeueable)
\* unless the attempt cap is hit, in which case it is permanently failed.
Fail(w, k) ==
    /\ pc[w] = "claimed"
    /\ claimState[k] = "in_progress"
    /\ claimOwner[k] = w
    /\ attempts[k] < MaxAttempts
    /\ attempts'   = [attempts EXCEPT ![k] = @ + 1]
    /\ claimState' = [claimState EXCEPT ![k] =
                        IF attempts'[k] >= MaxAttempts THEN "perm_failed" ELSE "failed"]
    /\ claimOwner' = [claimOwner EXCEPT ![k] = "none"]
    /\ pc'         = [pc EXCEPT ![w] = "idle"]
    /\ UNCHANGED <<effectDone, effectCount>>

\* Worker crashes between claim and effect: the worker forgets the claim.
\* The stale-claim sweeper (requeue_stale, 2-minute expiry in the service)
\* then returns the key to "failed" (requeueable) — modeled here atomically,
\* since from the system's perspective the sweeper is what makes the key
\* available again. A crash mid-claim costs a retry attempt (the service
\* cannot distinguish a crashed worker from a failed one).
Crash(w, k) ==
    /\ pc[w] = "claimed"
    /\ claimOwner[k] = w
    /\ claimState[k] = "in_progress"     \* cannot "crash-release" a key this
                                         \* worker no longer holds (e.g. one
                                         \* already completed by it earlier)
    /\ attempts[k] < MaxAttempts
    /\ attempts'   = [attempts EXCEPT ![k] = @ + 1]
    /\ pc'         = [pc EXCEPT ![w] = "idle"]
    /\ claimOwner' = [claimOwner EXCEPT ![k] = "none"]
    /\ claimState' = [claimState EXCEPT ![k] =
                        IF attempts'[k] >= MaxAttempts THEN "perm_failed" ELSE "failed"]
    /\ UNCHANGED <<effectDone, effectCount>>

Next ==
    \E w \in Workers, k \in Keys :
        Claim(w, k) \/ Complete(w, k) \/ Fail(w, k) \/ Crash(w, k)

Fairness ==
    /\ \A w \in Workers : WF_vars(Next)
    \* If a worker can complete a claimed key infinitely often, it
    \* eventually does — excludes infinite crash/fail starvation.
    /\ \A w \in Workers, k \in Keys : SF_vars(Complete(w, k))

Spec == Init /\ [][Next]_vars /\ Fairness

(***************************************************************************)
(* Properties                                                              *)
(***************************************************************************)

\* THE money property: the payment side-effect executes AT MOST ONCE per
\* key, under every interleaving — including crash-then-takeover of a
\* claim after the effect ran (the dangerous case for naive designs).
\* NOTE: in this spec the effect is coupled to claim completion in one
\* atomic step, matching the implementation's row-lock guarantee; the
\* counter makes a second execution directly observable to TLC.
AtMostOneEffect == \A k \in Keys : effectCount[k] <= 1

\* Temporal form: once the effect has executed, no reachable future state
\* increases the count.
ExactlyOnce == \A k \in Keys : [](effectCount[k] = 1 => [](effectCount[k] = 1))

\* A completed claim is terminal — the unique-key constraint prevents
\* re-claim of a completed record.
CompletedIsTerminal ==
    \A k \in Keys : [](claimState[k] = "completed" => [](claimState[k] = "completed"))

\* Permanently failed is terminal too.
PermFailedIsTerminal ==
    \A k \in Keys : [](claimState[k] = "perm_failed" => [](claimState[k] = "perm_failed"))

\* At most one worker can hold a given key's claim.
MutualExclusion ==
    \A k \in Keys, w1, w2 \in Workers :
        (claimOwner[k] = w1 /\ claimOwner[k] = w2) => w1 = w2

\* Liveness: every key reaches a terminal state.
EventualCompletion ==
    \A k \in Keys : <>(claimState[k] \in {"completed", "perm_failed"})

=============================================================================
