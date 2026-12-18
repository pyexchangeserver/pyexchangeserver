# Inbox-rules editor (webmail) and the sending-rule safeguards

Status: design note, written before the code. It says what is built, which data it reads and
writes, where the trust boundaries are, and the threats with their mitigations. The tests named in
the threat list pin each mitigation.

## What it is

Settings > Mail > **Rules** in webmail lists, creates, edits, enables, disables, reorders and
deletes the user's server-side inbox rules. They are the **same rows** (`InboxRule`) that Outlook
and Apple Mail manage through EWS `GetInboxRules` / `UpdateInboxRules` and that
`rules/engine.py` runs at delivery. Nothing about a rule is stored for the web only.

* **Conditions** (what the engine evaluates; nothing else is offered): the sender contains, the
  subject contains, the body contains, sent to (To) contains, or **all messages**. Several
  conditions are ANDed; several values in one condition are ORed. The engine has no exceptions
  (a non-empty `t:Exceptions` makes a rule inert), so the editor has none.
* **Actions:** move to a folder, copy to a folder, mark as read, delete (a move to
  Deleted Items, which can be got back), stop processing more rules, **forward** (a new message
  from you, the original inline), **forward as an attachment**, **redirect** (the original is
  resent untouched: same From, same DKIM signature, our SRS envelope and ARC seal), and **reply
  with a template** (a draft of yours, used as the reply text).
* **Categories** are Outlook labels that neither webmail nor Apple Mail shows, so the form has no
  "Categorize as" field. A rule made in Outlook (or by the engine) with categories stays editable: the
  form says it also adds the category and offers a checkbox to remove it; a save otherwise keeps the
  stored categories as they are (taken from the stored rule, never from the posted form).
* Forward and redirect are two separate, explained choices; the form says in one sentence what each
  does to the sender, the recipient and the headers.
* Reorder is up/down buttons (keyboard friendly, no drag); the order is the `priority` column.

### Shared write path

`rules/editor.py` holds the one model: `RuleSpec` (conditions, actions, name, enabled). The webmail
form builds a `RuleSpec`; the editor makes the stored row from it by calling the very functions the
EWS write path uses (`rules/lowering.py`: `predicate_query`, `verbatim_xml`, `in_sequence_order`,
over a `t:Conditions` element built from the spec; `ews/operations/updateinboxrules.py` imports them
from there). The web must never import `ews`, so `rules/lowering.py`, `editor.py`, `changes.py` and
`safeguards.py` import nothing from it (a test pins that, and `tests/web/test_import_rules.py` lists
them as what the web may import); the one `ews` thing the editor needs, the reply-template id, is
made by `rules.engine.template_ref`, which the editor imports lazily. So the AQS predicate, `conditions_xml` and
`actions_json` are byte-identical to what an EWS client's equivalent request would store.
`spec_of()` goes the other way: it reads `conditions_xml` / `actions_json` back into a spec and
**only returns one if re-lowering it reproduces the stored predicate and actions exactly**. A rule
made in Outlook with a condition or exception the editor cannot show (importance, size, categories,
exceptions...) is listed, can be enabled/disabled/reordered/deleted, and is marked "edit in
Outlook"; the editor never rewrites what it cannot represent.

The validation that protects against abuse (`rules/safeguards.py`) is shared by both write paths:
destination syntax, own-address refusal, per-rule and per-mailbox caps, the per-domain outside
switch. EWS `UpdateInboxRules` calls it from `_parse_actions`, so an Outlook rule gets the same
refusals (as `InvalidValue` / `UnsupportedRule` validation errors) and the webmail cannot be used
as a way round them or vice versa.

## Safeguards (owner decision: outside forwarding allowed for everyone, with safeguards)

1. **Re-authentication (webmail).** Any change that adds, changes or turns on a rule that
   **sends** mail (forward, forward as attachment, redirect, reply) needs the account password, and
   the two-step code when two-step is on, typed **in that request**. It goes through the sign-in
   limiter (`SignIn.guarded_check`) like every other web credential check. No "recently
   authenticated" flag is kept. What counts is decided by `rules_model._guarded`, which makes the
   change, compares the sending rules before and after (`rules/changes.py`) and undoes it unless the
   request is authenticated: a new or re-enabled sending rule; other actions; **other conditions or
   stop flag of an enabled sending rule** (a widened rule sends more); a **rule above it that
   stopped the rules and no longer does** (a stop rule, or one that deletes, turned off, deleted,
   cut of its stop flag, or the sending rule moved above it); a **different reply template**.
   Independently, **a new or changed destination needs the password on any rule, on or off** (an off
   rule is one click from on). Not asked: renaming, turning a sending rule off, deleting it, moves
   and edits that only narrow what reaches it, cutting a rule's destinations down. The list's
   one-click enable is not offered for a sending rule and the endpoint refuses it; a rule that waits
   for confirmation (see "Two-step and EWS" below) has its own password-and-code form. EWS clients
   authenticate each request with an [app password](operations.md#app-passwords) for two-step accounts
   or the account password otherwise.
2. **Two-step and EWS.** EWS `UpdateInboxRules` has no second factor, so for an account with
   two-step on a sending rule that is created, changed (destinations, conditions, stop flag, or a
   rule above it stops shielding it) or enabled over EWS is stored **off and marked awaiting
   confirmation** (`inbox_rule.awaiting_confirmation`). EWS still answers Success (Outlook must not
   break) and `GetInboxRules` shows it disabled. It becomes active only when the owner confirms it
   in webmail (Settings > Rules > Confirm, `POST .../{id}/confirm`) with password and code. A
   rule sent again unchanged while it waits stays waiting and is not told again. Accounts without
   two-step: unchanged (the EWS password is the only factor they have).
3. **Notice mail.** Every change, from webmail or EWS, that adds, changes (actions, conditions,
   what shields it) or enables a sending rule sends the account a notice in its own Inbox
   (`adminops.notices`, delivered with `hooks=False`: no rules run on it, so a forwarding rule
   cannot carry the notice out; no auto reply; never queued for relay): which rules and where they
   send, when, from which address and client, and how to undo it. For a rule held for confirmation (see "Two-step and EWS" above) it says
   the rule waits and where to confirm it. Under EWS impersonation it names the account that signed
   in. Text from outside in it (rule name, User-Agent) is stripped of controls and of Unicode
   format characters (category Cf: bidi overrides and isolates, zero-width), so it cannot make a
   line read as another. The notice is also pushed to the admins' ntfy hook, with its own sentence
   (the account and "awaiting confirmation" or "added or turned on"; the one push that names
   someone, by owner decision).
4. **Admin visibility and switch.** The admin gets *Forwarding* (under Domains): every rule that
   forwards, redirects or replies, **on, off, or waiting for its owner's confirmation** (user,
   kind, destinations, state, since when) and, per domain, "Allow forwarding to outside
   addresses" (`mail_domain.allow_outside_forwarding`, default on). Off: a rule of a mailbox in
   that domain whose forward/redirect names an address that is not a **user or alias of this
   server** (`user_by_address`; a mailbox-less address at a hosted domain bounces or lands in a
   catch-all, which is mail leaving) is refused when written (webmail and EWS) and skipped when
   mail is delivered (rules written before the switch flipped). A reply goes to the sender of the
   message, not to an address the rule names, and is not governed by the switch.
5. **No spam out.** A message delivered to Junk, moved to Junk by an earlier rule, or stamped
   `X-Spam-Status: Yes` by our filter is never forwarded, redirected or auto-replied. (Rules do not
   run on Junk deliveries at all today; the guard also covers the rule that files into Junk first.)
6. **Limits.** At most 5 destinations in one rule, 20 across a mailbox's rules (counted when
   written), and at most 100 rule sends an hour per mailbox, counting **only outside recipients**
   (addresses that are not a user or alias of this server: mail between the server's own users
   sends nothing out), counted at send time from the queue's rows (`ix_outbound_mailbox_created`).
   Over the cap the outside recipients are dropped and logged, and the owner gets one notice mail
   per mailbox per hour. A mailbox whose rules are over the first two limits from before they
   existed can still delete, turn off, rename and cut down rules, and Outlook may send a legacy rule
   again unchanged; only a change that adds a destination is refused.
7. **Destinations** are single, well-formed addresses (RFC 5322 atom local part or RFC 6531,
   A-label domain, 254/64 length, nothing else: no display name, comma, quote, angle bracket, CR/LF
   or other control), never at an IP address or a number (a last label of digits), never one of the
   mailbox's own addresses (primary or alias).
8. **Reply templates.** A reply uses a **private copy** of the draft chosen: when the rule is saved
   in webmail, the draft's subject and body are copied into a hidden associated message of the Inbox
   (class `IPM.Note.Rules.ReplyTemplate.Microsoft`, as Exchange keeps them) and the rule names the
   copy, so editing or deleting the draft later changes nothing the rule sends. Choosing a template
   is a change of what is sent (password + notice); the copy is deleted when replaced or when the
   rule is deleted. A template an email program named over EWS is the program's item as before.
9. **Folders** named in a form are looked up inside the user's own mailbox; an id of another
   mailbox does not resolve and is refused.
10. **CSRF / Origin** as every webmail POST (the global verifier); every text input is bounded.

## Threat list

Tests are under `tests/`: `W` = `web/mail/test_rules_web.py`, `E` = `rules/test_rules_editor.py`,
`S` = `rules/test_rules_safeguards.py`, `F` = `web/admin/test_forwarding_panel.py`,
`N` = `web/admin/test_notices.py`, `P` = `adminops/test_pushhook.py`,
`M` = `store/test_migrations.py`, `I` = `web/test_import_rules.py`.

| # | Threat | Mitigation | Test |
|---|--------|-----------|------|
| T1 | A stolen session cookie adds a forward-everything rule | password (+ code) in the same request; the one-click enable is refused for sending rules | W `test_sending_rule_needs_password`, `test_confirmation_is_per_request`, `test_enable_endpoint_refuses_sending_rule` |
| T2 | A known password but no second factor does the same, in webmail or over EWS | webmail: the code is required when two-step is on (and its budget/lock applies); EWS: for a two-step account a created, changed or enabled sending rule is stored off and awaits confirmation in webmail with password + code | W `test_two_step_code_required`, `test_confirming_a_rule_from_an_email_program_needs_password_and_code`; E `test_ews_sending_rule_of_a_two_step_account_is_stored_off_until_confirmed`, `test_ews_change_and_enable_of_a_sending_rule_are_held_too`, `test_ews_rule_that_does_not_send_is_not_held_for_two_step` |
| T3 | The owner never notices a hostile rule | notice mail on every add/change/enable of a sending rule, webmail and EWS; also an ntfy push (a fixed sentence, no address) | E `test_ews_forward_rule_sends_a_notice_with_source_and_undo`, `test_notice_not_repeated_for_unrelated_edit_but_sent_on_enable`; W `test_sending_rule_needs_password`; P `test_a_sending_rule_change_says_what_happened_and_names_nobody` |
| T4 | A forwarding rule carries the notice (or any server mail) out | notices are delivered `hooks=False`; no rule runs on them | E `test_notice_is_not_forwarded`; N `test_a_notice_does_not_run_inbox_rules_or_hooks` |
| T5 | Data leaves to outside domains where the admin forbids it | per-domain switch, refused at write (both paths), skipped at delivery; a hosted domain with no such user or alias does not count as local | E `test_ews_outside_forwarding_switch`; S `test_outside_switch_skips_at_delivery_a_rule_written_before`, `test_with_outside_forwarding_off_a_destination_must_be_a_user_or_alias`, `test_with_outside_forwarding_off_delivery_skips_an_address_nobody_answers_to`; F `test_switch_is_sensitive_and_audited` |
| T6 | Spam is forwarded on, damaging our reputation | no send for Junk, X-Spam Yes, or an earlier-rule move to Junk | S `test_junk_is_never_sent_on`, `test_rule_that_files_into_junk_first_does_not_forward`, `test_reply_is_not_sent_for_spam` |
| T7 | Loops and amplification (forward to a list that replies, two mailboxes forwarding to each other) | existing guards (auto-generated, self, reflect-back, `hooks=False` copies) plus the caps: 5 per rule, 20 per mailbox, 100 outside sends/hour | S `test_hourly_cap_skips_and_logs_once`, `test_destination_caps`; E `test_ews_destination_caps` |
| T8 | Header injection or a multi-recipient string in a destination | single-address validator; CR/LF, comma, quote, angle brackets refused | S `test_destination_validation_and_idn`; W `test_header_injection_in_destination`; E `test_ews_refuses_bad_destinations` |
| T9 | Forwarding to oneself / own alias (loop) | refused at write, dropped at delivery | S `test_own_address_and_alias_refused` |
| T10 | A rule moves mail into someone else's folder | folder fid resolved only inside the user's mailbox | W `test_foreign_folder_refused`; E `test_foreign_folder_refused` |
| T11 | Cross-site form post | global Origin + CSRF verifier | W `test_csrf_required` |
| T12 | Oversize / hostile input (huge strings, many values, control chars, XML-illegal text) | per-field and per-count bounds, control characters stripped, condition strings bounded | W `test_inputs_bounded`; E `test_condition_values_cannot_widen_a_rule` |
| T13 | Another user's rule edited by id | every lookup is `mailbox_id` + `rule_id`; unknown id is 404 | W `test_other_users_rule_404` |
| T14 | The editor corrupts or widens a rule it cannot represent | `spec_of` refuses a rule it cannot reproduce exactly; edit is refused; no write | E `test_unrepresentable_rule_not_editable`; W `test_ews_made_rule_is_editable_and_unrepresentable_is_not` |
| T15 | Race: two edits, or a flip of the switch between write and delivery | each write is one transaction; delivery re-checks the switch, caps and Junk when it sends | S `test_outside_switch_skips_at_delivery_a_rule_written_before` |
| T16 | Restart/crash between a rule's decision and its send | unchanged: the recorded `composing` row (pendingsend) | existing pendingsend tests |
| T17 | Reply template leaks another mailbox's draft, or a draft is rewritten after the rule was approved | the template id is resolved only in this mailbox and the editor lists only this mailbox's Drafts; the rule names a private copy taken at save time, and a new template is a password-and-notice change | W `test_reply_template_own_drafts`, `test_a_reply_template_is_a_copy_of_the_draft_as_it_was_when_the_rule_was_saved`; S `test_reply_template_from_own_drafts` |
| T18 | Admin page leaks rule content | it lists user, kind, destinations, state, date only; never message text; admin gate | F `test_a_non_admin_gets_404`, `test_lists_sending_rules_on_or_off_and_escapes` |
| T19 | Privacy: destinations in logs | log lines carry the mailbox id and counts only | review |
| T20 | Identity at send time | unchanged: forward/reply are From the owner's primary address; redirect keeps the original From under SRS, ARC-sealed, never DKIM-signed by us | existing engine tests |
| T21 | A cookie holder widens an enabled sending rule (conditions, stop flag), or shields it less (turns off, deletes or moves a stop rule above it, moves it up) | every webmail write is compared before/after and undone without password (+ code); a notice follows | W `test_widening_an_enabled_sending_rule_needs_the_password_and_tells_the_owner`, `test_reordering_or_removing_a_stop_rule_above_a_sending_rule_needs_the_password`, `test_moves_that_narrow_what_reaches_a_sending_rule_or_remove_it_are_free`; E `test_ews_turning_off_a_stop_rule_above_a_sending_rule_holds_the_sending_rule` |
| T22 | A cookie holder stages a disabled rule forwarding outside | a new or changed destination needs password (+ code) on any rule; the admin panel lists off and waiting rules | W `test_a_destination_needs_the_password_even_on_a_rule_that_is_off`; F `test_lists_a_rule_that_waits_for_its_owner_and_one_that_is_off_with_their_state` |
| T23 | A mailbox over the caps from before them is locked out of deleting/turning off rules, or an unchanged legacy rule re-sent by Outlook fails | the caps refuse only a change that adds a destination | E `test_an_over_cap_mailbox_can_still_delete_and_turn_off_over_ews`, `test_an_unchanged_over_cap_rule_sent_again_is_accepted_but_not_grown`; W `test_an_over_cap_mailbox_can_still_save_delete_and_turn_off_in_webmail` |
| T24 | Outside senders use up the hourly cap and the owner does not know | only outside recipients count (mail to the server's own users does not); one notice per hour when the cap is hit | S `test_mail_to_the_servers_own_users_does_not_use_up_the_hourly_cap`, `test_the_owner_is_told_once_an_hour_that_the_cap_was_reached`; M `test_the_rules_revision_adds_its_columns_and_the_hourly_count_index_and_round_trips` |
| T25 | Text from outside (rule name, User-Agent) forges a line of the notice | controls and format characters (Cf) stripped | N `test_bidi_and_other_format_characters_are_stripped_from_text_from_outside`, `test_text_from_outside_cannot_forge_a_header_or_carry_markup` |
| T26 | EWS impersonation hides who changed the rules | the notice names the authenticated principal | E `test_under_impersonation_the_notice_names_the_account_that_signed_in` |
| T27 | A destination at an IP address or a number | refused at write | S `test_a_destination_at_an_ip_address_or_a_number_is_refused` |
| T28 | The web reaches `ews` through the rules editor | editor, lowering, changes and safeguards import no `ews`; the web's import test lists them | E `test_the_modules_the_web_uses_import_no_ews`, `test_the_lowering_namespaces_are_the_wire_ones`; I |

**Residual:** a reply template that an email program names over EWS is that program's item, not a
copy; an EWS client of an account without two-step has only the password, as it always had; an EWS
reorder that only moves a sending rule away from the stop rules above it is held (two-step) but not
refused.

## Data model

Columns: `mail_domain.allow_outside_forwarding` (boolean, default true), `inbox_rule.sending_since`
(when a rule last gained or changed what it sends) and `inbox_rule.awaiting_confirmation` (boolean,
default false: written over EWS for a two-step account, stored off); and the index
`ix_outbound_mailbox_created` on `outbound_message (mailbox_id, created_at)` for the hourly count.
All in the one migration `e5a1c7d3b9f2` with server defaults, so the previous release ignores
them. No new table: the hourly count reads the `outbound_message` rows rules already record
(`compose_spec`, `created_at`), and a reply template's copy is an ordinary hidden `item`.

## Not done

No exceptions (the engine does not evaluate them), no importance/size/date/category conditions
(the engine does not evaluate them), no per-sender dedupe of reply-with-template (engine
behaviour), no PermanentDelete (the engine does not offer it).
