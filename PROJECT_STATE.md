# Ulysses CRM - Project State

**Last updated:** December 2, 2026
**Current production version:** v1.10.11
**Local release candidate:** v1.10.12
**Current branch:** main
**Current checkpoint:** 0f3efd5
**Session mode:** AI Summarization Maintenance / Locally Validated

## Current Architecture

Ulysses CRM is a Flask/PostgreSQL application deployed through GitHub to Render.

Primary domain modules currently include:

- `engagements.py`
- `tasks.py`
- `attention.py`
- `push_subscriptions.py`
- `push_delivery.py`
- `activity_engine.py`
- `calendar_activity.py`
- `calendar_feed.py`
- `calendar_ics.py`

Application version is maintained in `version.py`.

## Development Rules

The governing project rules remain in:

- `docs/ULYSSES_CRM_CANON.md`
- `docs/ui_consistency_checklist_v2.md`

Key operating rules:

- Repository state is the source of truth.
- Database schema is authoritative.
- Production data is sacred.
- Develop and validate locally before production.
- No silent refactors.
- Preserve history over destructive deletion.
- Templates are contracts.
- UI changes must follow established Ulysses patterns.
- Production deployments require truthful version increments.

## Timezone Strategy

Scheduling-critical timestamps use timezone-aware values.

Ulysses uses:

- PostgreSQL `TIMESTAMPTZ` for scheduling-critical instants.
- Timezone-aware Python datetimes.
- The authenticated account's configured timezone for runtime display, scheduling, and calendar presentation.
- `America/New_York` as the current/default account timezone when no different valid account timezone is configured.
- Browser `datetime-local` values as account-local wall time before conversion to UTC.
- UTC instants converted to the account timezone before display or date-based grouping.
- Date-only values remain true dates and must not be converted into artificial timed instants.

Do not introduce naive datetime handling into scheduling-critical code.

## Attention Engine

Current state:

- V1A - Attention evaluator: COMPLETE
- V1B - Dashboard Attention UI: COMPLETE
- V1C - Push subscriptions: COMPLETE
- V1D - Web Push delivery: COMPLETE AND PRODUCTION VALIDATED
- V1E - Notification orchestration and deduplication: DEFERRED / NEXT PLANNED PHASE
- V1F - Scheduled production dispatcher: DEFERRED

Automatic notification dispatch remains disabled.

Current maintenance work must not expand into V1E unless explicitly approved.

## Current Maintenance Queue

### 1. Associated Contacts Edit Bug - COMPLETE

Fixed and locally validated September 17, 2026.

- Added the missing `update_contact_association()` helper.
- Preserved the existing live Edit Association UI and route.
- Update is tenant-safe and verifies that the association includes the current contact.
- Notes and relationship edits were manually tested and confirmed persistent.
- Application version bumped to v1.10.6.
- Implementation checkpoint: `c7a4b80`.

### 2. Engagement Navigation - COMPLETE

Fixed and locally validated September 17, 2026.

- Changed the ordinary View / Edit Engagement page-level navigation from `Back` to `Back to Contact`.
- Preserved the existing destination to the associated Contact's Engagements section.
- Follow-up navigation was already correctly labeled `Back to Contact` and was left unchanged.
- Application version bumped to v1.10.7.
- Implementation checkpoint: `540a470`.

### 3. Open House Archiving - COMPLETE

Completed and locally validated September 18, 2026.

- Added `archived_at timestamptz` to `open_houses`.
- Active Open Houses are the default operational view.
- Added separate Active and Archived views.
- Added tenant-scoped POST-only Archive and Unarchive actions.
- Archiving preserves the Open House record and sign-in history.
- Archived Open House detail and CSV export remain accessible to the owner.
- Archived public sign-in links display a closed message and cannot process new sign-ins.
- Unarchiving restores the same public sign-in link.
- Application version bumped to v1.10.8.
- Local migration: `docs/migrations/2026_09_17_open_houses_add_archived_at.sql`.
- Implementation checkpoint: `005cd21`.
- Production database migration completed and verified September 17, 2026.
- Production v1.10.8 deployed and fully validated September 17, 2026.
- Production validation confirmed Active/Archived views, preserved sign-in history and CSV access, Archive/Unarchive lifecycle, and public sign-in closure/restoration.

### 4. Dashboard Follow-ups Mobile Layout - COMPLETE

Completed and locally validated September 17, 2026.

- Added a dedicated responsive mobile Follow-up presentation without changing Follow-up behavior.
- Mobile hierarchy presents contact name and due date first, followed by Last Engagement context and actions.
- Preserved the existing desktop table while refining desktop column proportions.
- Constrained the desktop Name column and allowed Last Engagement to use the flexible remaining width.
- Last Engagement detail is limited to two lines by default with an in-place `See more` / `See less` control.
- Preserved the existing Open and Done actions.
- No database, query, Follow-up lifecycle, or Attention Engine changes were required.
- Application version bumped to v1.10.9.
- Implementation checkpoint: `26478f1`.
- Production v1.10.9 deployed and validated September 17, 2026.
- Production validation confirmed desktop and mobile responsive presentation and working `See more` / `See less` behavior.

### 5. Listing Checklist Management - COMPLETE

Completed, deployed, and production validated September 18, 2026.

- Seller checklist items can be added per contact with optional due dates.

- Seller checklist items are removed operationally through archival rather than destructive deletion.

- Seller checklist updates and archival are tenant-scoped.

- Existing Seller checklist history is preserved.

- Buyer Checklist was modernized from fixed `buyer_profiles` boolean fields to independent per-contact checklist item records.

- Existing Buyer checklist values were migrated without changing their completion state.

- Buyer checklist items support completion status, optional due dates, custom items, and archival removal.

- Legacy Buyer checklist columns remain in `buyer_profiles` as a safety net but are no longer written by the application.

- Seller production migration: `docs/migrations/2026_09_18_listing_checklist_add_archived_at.sql`.

- Buyer production migration: `docs/migrations/2026_09_18_buyer_checklist_items.sql`.

- Seller implementation checkpoints: `5e3bf1e`, `4d99a4a`, `6d2220a`.

- Buyer implementation checkpoint: `83f401e`.

- Production Seller migration verified with 345 existing checklist rows preserved.

- Production Buyer migration verified with 98 expected rows, 98 matched rows, and 0 mismatches across 14 Buyer Profiles.

- Production application deployed through checkpoint `83f401e`.

- Application version bumped to v1.10.10.

### Deferred Maintenance Note

- Intermittent stale `Please log in to access this page.` flash messages have occasionally appeared while the user is already authenticated, on both desktop and mobile.
- During September 17, 2026 production validation, two identical messages were present but did not return after dismissal and Dashboard refresh.
- No authentication change was made because the issue was not reproducible on refresh and existing login protection appeared to be functioning normally.
- Investigate only when the behavior can be reproduced reliably.

## Calendar Foundation - COMPLETE AND PRODUCTION VALIDATED

Completed September 20, 2026 through checkpoint `0f67799`.

The legacy direct Follow-up ICS implementation has been replaced by the shared Calendar architecture:

`Activity Engine -> Calendar Integration Layer / Adapter -> ICS serializer -> /followups.ics`

Current Calendar rules:

- `/followups.ics` is one consumer of Ulysses Calendar services, not the Calendar architecture itself.
- Calendar retrieval is tenant-isolated by exact `user_id`; there is no admin bypass.
- External calendar subscriptions use per-user credentials. The credential resolves exactly one owning user.
- Raw calendar credentials are returned only when generated and are never stored.
- Regenerating a Calendar Feed revokes the prior active credential.
- Calendar Feed management is available at `More > Calendar Feed`.
- Only `calendar_eligible` Activities are exported.
- Timed Activities are converted to the credential owner's account timezone.
- Date-only Activities remain true all-day events.
- Calendar event UIDs are derived from stable Activity identity.
- ICS serialization contains no database, tenant, authentication, or Flask logic.
- Invalid, missing, revoked, or otherwise unusable credentials return the same non-disclosing Calendar Feed unavailable response.
- Safari Calendar subscription was manually validated against the local feed.
- Calendar route, credential management, adapter, and serializer tests are in place.
- Full local suite passed: 84 tests.
- Production deployment and end-to-end Calendar validation completed September 20, 2026.
- Production migration `docs/migrations/2026_09_20_users_add_timezone_name.sql` was applied successfully; all existing production users were assigned `America/New_York`, with a non-null account timezone and the intended default.
- Production migration `docs/migrations/2026_09_20_calendar_feed_tokens.sql` was applied successfully; the per-user credential table and active-user/token-hash uniqueness indexes were verified.
- Production Calendar Feed credential generation was manually validated.
- A production Calendar subscription successfully returned real Ulysses Engagement Follow-up Activities.
- No Transaction Deadline Activity was available during production QA, so the production all-day deadline path remains covered by automated/local validation rather than a live production example.
- Regenerating the production Calendar Feed credential successfully revoked the prior credential; the old subscription URL returned the expected unavailable/error response.
- Production environment requirements `TOKEN_PEPPER` and `PUBLIC_BASE_URL` were confirmed present without exposing their values.

### Future Calendar Connection UX

The credential-bearing subscription URL remains part of the Calendar integration protocol, but it should not need to be exposed during the normal user experience.

Preferred future UX:

- Present provider-oriented connection actions such as Apple Calendar, Google Calendar, and Outlook where supported.
- Generate and pass the per-user credential through the connection workflow rather than requiring routine manual URL handling.
- Use confirmation UI for connecting, resetting, or revoking a Calendar connection.
- Preserve an Advanced / Manual Setup option that exposes the one-time subscription URL for unsupported calendar clients or troubleshooting.
- The existing security model remains unchanged: raw credentials are not stored, credential ownership remains tenant-specific, and resetting a connection revokes the prior active credential.

Implementation checkpoints:

- `59c10e8` - Use account timezone in Activity Engine
- `931832b` - Add per-user calendar feed credentials
- `beae871` - Add Activity Engine calendar adapter
- `231e9f0` - Add Activity calendar ICS serializer
- `0f67799` - Integrate tenant-isolated Activity calendar feed

## Tenant-Isolation Security Audit - COMPLETE

Completed September 21, 2026 through checkpoint `3d5511d`.

The repository-wide tenant-isolation audit is complete: **14 of 14 major audit clusters cleared**.

Permanent security invariant:

- Every CRM read, mutation, export, search, association, calendar/feed path, AI/Assist retrieval path, background consumer, public-token workflow, and future voice/document client must preserve exact user-level tenant isolation.
- There is no administrator or owner bypass to another user's CRM records.
- Direct-object access must validate tenant ownership at the data-access boundary and should return not-found behavior for foreign records where applicable.
- Child records without their own `user_id` must inherit ownership through a tenant-validated parent relationship.
- AI/Assist may never be used as a path around these boundaries.
- New features must fail closed rather than fall back to unscoped CRM data.

Audit hardening covered dashboard queries, buyer properties, special dates, checklist records, engagements/follow-ups, seller profiles, AI/search retrieval, interactions, exports, public-token workflows, push subscriptions, and other legacy/direct-object paths.

Final adversarial regression coverage explicitly verifies cross-tenant denial even when the authenticated user has the `owner` role. Public Open House and newsletter token workflows derive tenant ownership from the token-owned record rather than caller-controlled tenant input. Push subscription ownership cannot be reassigned or deactivated across tenants.

Final audit validation:

- Adversarial tenant-boundary suite: **7/7 passing**
- Full automated suite: **130/130 passing**
- `git diff --check`: clean
- Final audit checkpoint: `3d5511d` (`Complete tenant isolation audit`)

The audit also exposed and corrected an unrelated newsletter signup email-normalization typo. No unresolved cross-tenant vulnerability was identified at audit completion.

## Ulysses Assist - ARCHITECTURAL DIRECTION LOCKED

Ulysses Assist is a conversational interface to Ulysses, not an AI feature bolted onto Ulysses.

Assist must operate through bounded Ulysses-owned services and tools. The model must never receive unrestricted database access or a wholesale database dump.

Non-negotiable Assist invariants:

1. Tenant isolation is enforced below the AI layer. No user, administrator, Assist request, background job, API, or future voice client may use AI as a path around user-level data isolation.
2. Entity resolution occurs before synthesis. A name, property, listing, transaction, or other reference must be resolved to authorized CRM entities before related records are assembled.
3. Cross-client contamination is prohibited. Context may expand across contacts only through explicit Ulysses relationships or other authoritative CRM associations.
4. CRM facts are source-grounded. Important factual assertions should retain the Ulysses record or object from which they were retrieved.
5. Conversation state is not authoritative CRM data. Conversational context may preserve references such as "they" or "that transaction," but current CRM facts must be retrieved from authoritative Ulysses data when they matter.
6. Reads and writes are separate operations. Assist may retrieve and summarize authorized data naturally. Mutations must pass through defined Ulysses services/actions that validate ownership, permissions, data shape, and business rules.
7. The model must not directly write SQL or manipulate database rows.
8. If a requested fact is not established by authorized Ulysses data, Assist must not invent it.

The intended retrieval pattern is:

`Authenticated User -> Entity Resolution -> Tenant-Scoped Ulysses Services -> Bounded Retrieval Envelope -> Assist`

The intended mutation pattern is:

`Assist Request -> Entity Resolution -> Proposed Structured Action -> Ulysses Validation / Authorization -> CRM Mutation`

The Activity Engine and Calendar Integration Layer are foundational services for Assist. Future consumers should use the same authoritative service layer rather than parse ICS or recreate Calendar logic.

## Assist Product Direction

Assist will begin web-first inside the authenticated Ulysses application, but the intelligence layer must be interface-independent and voice-ready.

The same Assist services are intended to support:

- the Ulysses web conversation interface;
- text conversation about contacts, engagements, Activities, transactions, listings, and Calendar;
- document intake and structured proposed CRM updates;
- one-tap mobile access;
- voice-first interaction;
- future mobile or native clients;
- notifications and daily briefings.

A future voice client may use a selected call name such as `Ulysses` or `Penelope`; this is a presentation preference and must not create a separate intelligence or data-access architecture.

Document intake is an Assist capability, not a separate source of CRM truth. Documents may be interpreted by AI, but proposed data must be resolved to the correct authorized CRM entities and validated by Ulysses before persistence.

## Task Foundation - ARCHITECTURE RESOLVED AND INTEGRITY HARDENED

Completed September 20, 2026 through checkpoint `3f09d45`.

Task is the canonical Ulysses work object. A Task may be associated with CRM context, but it does not require a Contact or any other parent record. Independent work such as `Send emails to commercial contacts`, `Send out mass mailer`, or `Start marketing campaign` uses the same Task model rather than a separate independent-task system.

Current Task semantics:

- A Task represents work the user needs to do.
- Contact, Transaction, Engagement, and Professional associations are optional CRM context.
- A Task with no association is valid.
- Due date/time describes when the Task is due.
- Completion/cancellation/snooze remain Task lifecycle behavior.
- Reminder is reserved for alert/notification behavior around work and should not become a duplicate work object.
- Activity Engine remains the normalized presentation layer for actionable CRM work.
- Task Calendar eligibility remains unchanged by this checkpoint; Tasks are not currently exported to the Calendar Feed.

Task association integrity is now enforced at the service boundary:

- Every supplied Contact, Transaction, Engagement, or Professional association must belong to the exact Task owner `user_id`.
- There is no administrator or cross-tenant bypass.
- When a Contact is supplied with a Transaction or Engagement, the related record must also belong to that Contact.
- A Transaction or Engagement may be associated without separately supplying a Contact when the authenticated user owns that record.
- These rules apply to Task creation and Task updates so future Assist/actions cannot bypass tenant ownership by calling the Task service directly.

Task due-time handling now follows the account-timezone contract:

- Browser `datetime-local` values are interpreted as wall time in the authenticated user's account timezone.
- Python receives timezone-aware datetimes.
- Stored `timestamptz` values remain instants.
- Existing timed Tasks are converted back to account-local wall time when rendered for editing.
- Full-page and modal Task editing both preserve an existing `due_at` instead of clearing it when unrelated Task fields are edited.

Validation at checkpoint:

- 98 automated tests passing.
- Task association regression coverage includes independent Tasks, Contact ownership, Transaction ownership/contact consistency, Engagement ownership/contact consistency, Professional ownership, and valid combined associations.
- Timezone regression coverage includes blank values, account-local input interpretation, aware-instant conversion, account-local edit formatting, and legacy naive wall-time preservation.

Implementation checkpoint:

- `3f09d45` - Harden Task integrity and timezone handling

## Client Relationships / Clients - COMPLETE AND PRODUCTION VALIDATED

Completed and production validated September 22, 2026.

Ulysses now distinguishes general Contacts from actual client representation. `Active Contacts` remains the existing activity-based concept and is not a synonym for Client.

Client relationships are first-class records rather than a boolean flag on Contacts. A Contact may have multiple relationships over time or simultaneous relationships such as Buyer and Seller.

Current Clients are non-archived Contacts with at least one current signed representation or service relationship. Past Clients have an ended relationship and no relationship that remains current. All Clients includes non-archived Contacts with any current or ended client relationship.

Archived is a CRM record-retention state, not a client lifecycle state. Ending representation preserves relationship history and does not archive the Contact.

The Contacts interface provides `Current`, `Past`, and `All` Client views. Client Type is relationship-derived and multiple applicable relationship types are aggregated without duplicating the Contact.

Tenant isolation applies to relationship reads, creation, ending, filtering, membership, and aggregation. Database constraints preserve tenant ownership across relationships and Contacts. There is no administrator or owner bypass.

Production migration and live production validation are complete.

Implementation checkpoint:

- `c0d491d` - Complete shared Client Relationship membership architecture

## Dashboard Create Contact - COMPLETE AND PRODUCTION VALIDATED

Completed and production validated September 22, 2026.

- The Dashboard Active Contacts action is now `Create Contact`.

- It opens the existing Contact creation workflow rather than introducing a duplicate form.

- Dashboard-origin Cancel, close, Escape, and backdrop dismissal return to the Dashboard.

Implementation checkpoints:

- `79f741d` - Add dashboard Create Contact shortcut

- `b8784c6` - Return dashboard contact creation on cancel

## Showings / Feedback - BUYER WORKFLOW COMPLETE AND PRODUCTION VALIDATED

Completed and production validated September 23, 2026 through checkpoint `0f3efd5`.

Showing architecture is resolved. A Showing is a first-class tenant-owned event rather than an Engagement or a `buyer_properties` record.

The shared Showing model supports Buyer and future Listing contexts:

- Buyer Showing records a property shown to one or more explicitly selected CRM Contacts.

- Listing Showing is designed for another agent showing the user's listing to their buyer. The external buyer does not need to become a CRM Contact.

- A Showing may optionally link to a Transaction, but touring a property does not itself create a Transaction.

- Showing participation is explicit through `showing_contacts`. Contact associations are candidates only and never imply attendance.

The Buyer Showing workflow supports creation, explicit attendee selection, property snapshot data, scheduled date/time, status, interest level, feedback, notes, editing, and deletion.

`Broker / Agent` is now a standard Professional category. A Showing may optionally reference a tenant-owned Professional through `showing_agent_professional_id`, while manual agent fields remain available as snapshot/fallback data.

Tenant isolation is enforced at both application and database boundaries. Composite ownership foreign keys protect Showing relationships to Transactions, Contacts, and Professionals. There is no administrator or owner bypass.

Migrations:

- `docs/migrations/2026_09_22_showings.sql`

- `docs/migrations/2026_09_22_showings_professional_agent.sql`

Validation:

- 34 dedicated Showing tests.

- Complete automated regression suite passes 183/183.

- Both production Showing migrations were applied and schema-verified before application deployment.

- Production deployed at `0f3efd5`, application version v1.10.11.

- Live production Buyer Showing creation and deletion were successfully validated September 23, 2026 with no application or database errors.

Implementation checkpoints:

- `f234e70` - Add Showing data foundation

- `0f3efd5` - Add buyer Showing workflow

Listing Showing UI remains future work and should use this shared Showing architecture rather than creating a parallel system.

## AI Engagement Summarization Reliability - LOCALLY VALIDATED

Completed local implementation and automated validation December 2, 2026.

Production summarization requests failed when transcripts exceeded the previous 25,000-character application limit.

Maintenance changes:

- Increased the summarization transcript limit to 100,000 characters.
- Centralized the limit in MAX_SUMMARIZE_TRANSCRIPT_CHARS.
- Added a dedicated AITranscriptTooLongError.
- Oversized transcripts return HTTP 400 with a descriptive error.
- Transcript validation precedes OpenAI client initialization.
- Malformed non-text transcript inputs are rejected.
- Engagement ownership is validated even when draft transcript text is supplied.
- Foreign engagements return HTTP 404 without administrator or owner bypass.
- Existing AI authorization and successful-request usage accounting are preserved.
- No silent transcript truncation.
- No database schema, AI model, subscription, or transcription upload limit changes.

Local validation:

- 19 dedicated AI summarization tests passing.
- Complete automated regression suite: 202/202 passing.
- OpenAI requests in the new regression tests are mocked.
- Git whitespace validation passed.

Release candidate: v1.10.12.

Production deployment, live model performance, and production worker timeout validation remain pending.

## Active Feature Backlog

Captured September 20, 2026 from the current approved feature-request list. These items are approved for planning, but inclusion here does not mean that architecture, implementation order, or release scope has been finalized.

### Activity / Task / Reminder Foundation

- Independent real-estate Tasks are supported by the existing Task model; no separate independent-task system is needed.
- Task / association / due-date semantics are resolved and the Task service boundary is tenant-hardened through checkpoint `3f09d45`.
- Add Reminder behavior for real-estate work. Reminder behavior may apply to Contact-associated or independent Tasks but should not create a duplicate work object.
- Future reminder delivery should consider integration with the user's external reminder/calendar environment while preserving Ulysses as the authoritative CRM context.
- Before Reminder implementation, define notification timing, recurrence/repeat behavior if needed, acknowledgement/dismissal behavior, and the relationship between reminders, Calendar eligibility, and future push notifications.

### Dashboard / Contact Workflow

- Consider isolating imported Contacts in a separate view/tab until they are activated or reactivated.

- Add search capability for Professionals.

### Buyer / Seller Data

- Add square footage, bedrooms, and bathrooms to Buyer and Seller sheets/profiles, including minimum requirements where applicable.
- Add per-square-foot pricing support for commercial leases.

### Transactions / Listings / Offers

- Add a Notes field to Transactions.
- Add an Agent field to Transactions.
- Design Listing and Offer status handling as a dedicated branch before implementation.

### Showings / Feedback

- Add the Seller / Listing Showing interface using the established shared Showing model.

- Surface cooperating/showing-agent Professional selection where useful in the Listing Showing workflow.

- Preserve the distinction between Showing, Offer, and Transaction. A Showing may link to a Transaction where appropriate, but an Offer remains a distinct business object.

### Reporting / Assist

- Add a daily interactions report or summary.
- Evaluate the daily summary as an Assist / Activity Engine capability so conversational briefings and traditional presentation do not develop conflicting interpretations of CRM activity.

### Checklist Polish

- Optional future polish for Transaction and Checklist tabs: subtle `Changes save automatically` text or a disabled `Auto-saved` indicator.
- This is not required for current functionality and should not displace higher-value work.

### Backlog Planning Notes

- Core Task semantics are resolved through checkpoint `3f09d45`; Reminder delivery semantics remain future work.
- The repository-wide tenant-isolation audit is complete. Preserve its invariants before exposing broader CRM retrieval services to Ulysses Assist.
- Showing architecture is resolved and the Buyer workflow is production-complete. Seller / Listing Showing UI remains future work on the same shared model.
- Calendar connection UX improvements remain banked for later; the current production Calendar Feed is functional and secure.
- Ulysses Assist remains architecturally approved but implementation has not begun.

## RESUME HERE

AI Engagement Summarization maintenance is locally validated for v1.10.12.

Complete release verification, commit, deployment, and production validation before resuming backlog enhancements.

The previous production version remains v1.10.11 until deployment is verified.


Maintenance / Stabilization queue completed September 18, 2026.

Calendar foundation completed and production validated September 20, 2026.

Task foundation architecture and integrity hardening completed September 20, 2026 through checkpoint `3f09d45`. Existing Tasks support CRM-associated and independent work. Reminder remains future alert/notification behavior rather than a separate work-object model.

Tenant-isolation security audit completed September 21, 2026 through checkpoint `3d5511d`. Tenant isolation is a permanent Ulysses invariant with no administrator or owner bypass.

Client Relationships / Clients completed and production validated September 22, 2026. Ulysses now has first-class client relationships, Current / Past / All Client views, explicit shared relationship membership, preserved history, and tenant-enforced Contact membership.

Dashboard Create Contact completed and production validated September 22, 2026 through `b8784c6`.

Buyer Showings / Feedback completed and production validated September 23, 2026 through checkpoint `0f3efd5`, application version v1.10.11.

Showing is now a first-class tenant-owned CRM event with explicit Contact attendance, optional Transaction association, optional tenant-owned Professional agent association, property snapshot data, scheduling, status, interest level, feedback, notes, edit, and delete behavior.

The shared Showing architecture supports Buyer and future Listing contexts. Buyer attendance is explicit and is never inferred from Contact associations. Listing Showing UI remains future work.

Both production Showing migrations were applied and verified before application deployment:

- `docs/migrations/2026_09_22_showings.sql`

- `docs/migrations/2026_09_22_showings_professional_agent.sql`

Showing validation at completion:

- 34 dedicated Showing tests.

- Complete automated regression suite: 183/183 passing.

- Production deployed commit: `0f3efd5`.

- Production application version: v1.10.11.

- Live production Buyer Showing create and delete workflow successfully validated with no application or database errors.

The intermittent stale `Please log in to access this page.` flash remains deferred until it can be reproduced reliably.

Broader mobile-friendly Ulysses UI work remains banked. The current GUI is functional but should receive a dedicated responsive/mobile pass rather than piecemeal fixes.

Ulysses Assist architecture remains directionally locked, but broader Assist implementation has not begun. Preserve the Calendar, Task, tenant-isolation, timezone, entity-resolution, source-grounding, and validated-mutation contracts when designing future work.

Next enhancement should be selected from the remaining Active Feature Backlog. Do not reopen completed Client, Dashboard Create Contact, or Buyer Showing architecture unless a regression or new requirement is identified.
