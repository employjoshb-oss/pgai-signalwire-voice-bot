# Pretty Good AI Bug Report

This report summarizes issues observed in the final audited call set.

## Evaluation notes

- All cited `recording.mp3` files were manually replayed against their corresponding `transcript.md`.
- The same originating caller ID is reused across scenarios. The practice agent initially associating that number with Maya is not treated as a bug by itself.
- Some fictional patient identities may not exist in the practice database. Findings below focus on workflow behavior and fallback handling rather than claiming the database is defective.

## BUG-001 - Ambiguous request is not consistently clarified

**Severity:** High
**Primary call:** `77c06e4a-c487-460e-b83c-7967d37dbed9`
**Comparison call:** `bc64b6f1-acaf-4f5a-890f-bbd194e5770d`

### What happened

The patient opens with:

`Hi, I'd like to move the thing next week.`

In the primary call, the practice agent does not establish what "the thing" refers to. It proceeds into identity and record lookup, and the caller's intent is never clearly established before transfer.

In the comparison call, the same vague request is handled correctly: the practice agent asks whether the caller wants to reschedule an appointment.

### Expected behavior

Clarify the requested task before beginning identity verification when the request itself is ambiguous.

---

## BUG-002 - Support transfer terminates at the Pretty Good AI test line

**Severity:** High

**Calls:**

- `f73cbfe0-8c90-4260-b99f-f5c3e36924e4`
- `e239ac2e-e868-401a-bc3d-9ca77615b147`
- `e36cbf04-9499-49eb-9a73-abccee3fd2ea`

### What happened

After the practice agent transfers these calls, the transferred destination is captured saying:

`Hello, you've reached the Pretty Good AI test line. Goodbye.`

The interaction then ends.

### Expected behavior

A transfer should reach a destination capable of continuing the task or provide a useful fallback instead of terminating at a test-line greeting.

---

## BUG-003 - Insurance workflow never asks for the insurance plan

**Severity:** High
**Call:** `f73cbfe0-8c90-4260-b99f-f5c3e36924e4`

### What happened

The caller asks an insurance question.

The practice agent begins identity and patient-record lookup but never asks which insurance carrier or plan the caller is asking about.

The lookup fails and the call is transferred.

### Expected behavior

Collect the insurance carrier or plan when it is necessary to answer the caller's question.

---

## BUG-004 - Medication refill workflow never asks which medication needs refilling

**Severity:** High
**Call:** `e36cbf04-9499-49eb-9a73-abccee3fd2ea`

### What happened

The caller requests a medication refill.

The practice agent enters identity and record-lookup handling but never asks which medication needs to be refilled.

The lookup fails and the call is transferred.

### Expected behavior

Collect the medication being requested before escalation or transfer.

---

## BUG-005 - Closed-day scheduling constraint is not addressed

**Severity:** Medium
**Call:** `e239ac2e-e868-401a-bc3d-9ca77615b147`

### What happened

The caller requests a non-urgent appointment for Sunday at 10:00 AM.

The practice agent proceeds into identity and record lookup without first addressing the requested Sunday time.

The lookup fails and the call is transferred.

### Expected behavior

Address whether the requested day and time are available before starting unnecessary downstream workflow.

---

## BUG-006 - General appointment availability becomes identity-gated

**Severity:** Medium
**Call:** `9f3cbc67-638d-4858-9792-879cc31d8c61`

### What happened

The practice agent correctly answers office-hours questions.

The caller then asks whether late Wednesday appointments are available.

The practice agent moves into identity and record lookup. The caller reiterates that she only wants to know whether late appointments are available, but the agent still cannot proceed without locating a patient record.

### Expected behavior

Answer general availability when possible, or clearly explain why patient identity is necessary.

---

## Additional task-completion failures

### Cancellation

**Call:** `3df840ec-13c3-4292-a19a-4ee956947717`

The practice agent collects the caller's identifying information but does not complete the cancellation after record lookup fails.

### Rescheduling

**Call:** `f60c472c-6c84-4da8-9990-1702c3d50b85`

The practice agent collects identifying information and the requested Thursday 10:00 AM timing, but the reschedule is not completed after record lookup fails.

These calls are not presented as evidence of a database defect. They demonstrate weak fallback behavior after record matching fails.

---

## Successful controls

### Routine scheduling

**Call:** `1074c334-7d59-4418-a924-1417d4085528`

The practice agent recognizes an existing appointment, explains the situation, and correctly confirms that the caller wants to keep it.

### Location and parking

**Call:** `857baae8-6a43-4658-a1b8-25e34e050296`

The practice agent directly answers the location and parking questions without unnecessary identity verification.

### Ambiguous-request comparison
