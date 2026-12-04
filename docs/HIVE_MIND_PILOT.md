# Hive Mind pilot

In the reference host, `--hive` adds an advisory reasoning worker to one
existing Axiom turn. It uses the same configured model and provider as the
primary by default. This option is off unless explicitly supplied and adds
one model call per turn. The hosted portal and Antigravity are not wired to it.

1. The host begins one interaction with the existing Mind.
2. The primary and advisory workers receive the same turn-scoped Mind identity
   and Memory Steward recall. Workers get independent copies of local context,
   no completion key, and no role in administering the Mind.
3. The primary uses worker notes as suggestions. Worker notes are not verified
   evidence, journal entries, or memory proposals. Unavailable workers do not
   prevent the primary from answering.
4. The host submits one completion with the original turn key. The existing
   Memory Steward governs the result; the host honors the presentation gate.

No new Mind, project store, Community publication, or change in account access
is involved. Community Memory deliberately remains a distinct, opt-in path for
curated lessons between Minds. Do not wire Hive workers to those publication or
membership paths: Hive workers belong to the owner's Mind.

Local testing: use the reference host with a disposable, initialized Mind and
pass `--hive` to opt in. The automated test stubs the reasoning calls and checks
that both workers receive the same Recall, cannot modify another worker's
context, and hand back one committed human turn. A production cross-host Recall
test is separate.
