# Verification audit

The approved plan groups findings by number. The labels below describe the checks used for each group.
Test names are searchable fragments under `tests/`. Most evidence tests live in `test_research.py`.
A limited entry describes a boundary on what Argus can establish.

## Installation

| Issue | Check | Evidence |
|---|---|---|
| Argus issue 1 | Both package layouts and the real shell entry point | `test_packaged_doctor`, `test_matching_installation_is_required_to_resume` |
| Argus issue 2 | A missing copy cannot establish a difference | `test_packaged_doctor`, `test_doctor_compares_the_cached_plugin_guard` |
| Argus issue 3 | Doctor shows agent settings and pending changes | `test_packaged_doctor`, `test_agent_updates` |
| Argus issue 4 | Exact runtime path and both explorer names | `test_a_subagent_event_through_the_gate` and README troubleshooting. Live result inconclusive. |

The one authorized Claude Code session used a disposable workspace and a harmless stand-in.
The control command returned `guard.error`. Claude never attempted the denial probe.
The stand-in recorded no calls. Neither live outcome was confirmed. The shell tests exercise the guard directly.

## Verification and research

| Finding | Check | Regression coverage |
|---|---|---|
| 1 | Independent conditional prediction | `rule_predicts_result_and_expires` |
| 2 | Boolean and equality conditions | `each_setting_needs_a_prior_scoped_observation` |
| 3 | Inline maps and literals | `rule_predicts_result_and_expires`, `static_result_must_be_rendered` |
| 4 | Conflicting rule or expectation | `expected_must_match_final_wait`, `each_setting_needs` |
| 5 | Negation and partial outcomes | `negation_and_incomplete_ticket_outcomes` |
| 6 | Qualifying record and observed filter | `an_invented_filter`, `url_and_unrelated_text`. A scoped observation or a matching response ties the filter to its result. See `filter_response_matches_the_observed_record`. |
| 7 | Scoped controls and latest values | `wrong_record_setting`, `each_setting_needs` |
| 8 | Reject comment and route citations as display rules | `rule_predicts_result_and_expires`, `no_declaration_only` |
| 9 | Check current observation before acceptance | `chromium_scopes_proof`, `a_build_deployed_during_the_prepass` |
| 10 | Incorrect result with independent bug confirmation | `failure_without_observation`, `record_page_files_a_failed_check`, `a_verify_run_through_the_cli` |
| 11 | Link screen and renderer | `static_result_must_be_rendered`, `rule_predicts_result_and_expires` |
| 12 | Bind a display expression to the field | `rule_predicts_result_and_expires` |
| 13 | Include unlisted settings | `a_partial_setting_list` |
| 14 | Derive record ownership from the expression | `rule_predicts_result_and_expires`, `cold_rule` |
| 15 | Keep accepted siblings on a correction | `multiword_search_and_each_repository_dependency` |
| 16 | Detect missing dependencies | `first_sync_with_disconnected_frontend`, `preparation_refresh_and_missing_source` |
| 17 | Check cited commits and file contents again | `cold_rule`, `rule_predicts_result_and_expires` |
| 18 | Serialize fact changes and reject conflicting modes | `simultaneous_conflicting_screen_facts` |
| 19 | Keep outstanding screens through replanning | `tabs_on_one_route`, `replan_keeps_unchanged` |
| 20 | Exhausted research and legacy evidence | `research_before_planning`, `upgrade_keeps_history` |

## Routing and screens

| Finding | Check | Regression coverage |
|---|---|---|
| 21 | Static path expressions | `static_routes_require_resolved_parents` |
| 22 | Unknown parents | `static_routes_require_resolved_parents` |
| 23 | Route object reaches router | `static_routes_require_resolved_parents`, `test_codemap_pw_test.py` |
| 24 | Reject competing owners | `ambiguous_owner`, `two_owners_block_a_broader_match` |
| 25 | Confirm related IDs together | `route_serving_and_live_scope`, `tab_pairs_remain_together` |
| 26 | Keep other discovered paths | `failed_concrete_candidate_keeps_other_links` |
| 27 | Separate requested records in both modes | `requested_records_get_independent_checks` |
| 28 | Concrete criterion bindings | `explicit_criterion_records_stay_distinct` |
| 29 | Frame and popup identity | `final_wait_rechecks_screen_parameters`, `saved_checks_require_a_visible_result` |
| 30 | Overlay and module evidence | `overlay_needs_its_source`, `route_serving_and_live_scope` |
| 31 | Visible expanded panel | `rendered_panel_and_enclosing_record` |
| 32 | Unique rendered text | `rendered_panel_and_enclosing_record`, `chromium_scopes_proof` |
| 33 | Nested record identity | `rendered_panel_and_enclosing_record`, `url_and_unrelated_text` |

## Replay and reporting

| Finding | Check | Regression coverage |
|---|---|---|
| 34 | Require the same network failure | `only_the_recorded_response_error` |
| 35 | Preserve operation and error details | `only_the_recorded_response_error`, `test_monitors.py` |
| 36 | Reproduce on the original path | `only_the_recorded_response_error` |
| 37 | Refuse stale scoped targets | `saved_checks_require_a_visible_result` |
| 38 | Clear stale proof in a batch | `scoped_wait_and_batched_frame_proof` |
| 39 | Retain lock during replacement | `replacement_keeps_lock_until_the_lease_is_dead` |
| 40 | Verify response identity | `wrong_response_agency`, `research_payloads_and_graphql_proof` |
| 41 | Current subscription observation | `live_proof_is_for_this_record`, `subscription_loss_and_malformed_replies`. See `live_observation_is_bound_to_route_entity_and_parent` for direct records with declared entity types. |
| 42 | Separate searches and enforce cursor continuity | `search_cursors_are_independent` |
| 43 | Keep cited query selectors only | `query_selector_is_cited_and_filtered` |
| 44 | Resolve explicit Sections | `resolve_page_finds_sections`, `a_section_page_check` |
| 45 | Alternative coverage | `required_screens_and_explicit_alternatives` |
| 46 | Preserve failed alternatives | `required_screens_and_explicit_alternatives`, `tabs_on_one_route` |
| 47 | Report sanitized check details | `record_page_files_a_failed_check`, `the_report_says_what_each_verified_obligation`, `long_evidence_fields` |
| 48 | Keep instructions ahead of research notes | `a_criterion_steps_brief`, `brief_caps_hold` |
| 49 | Bound planning and reporting reads | `hundred_tabs_share_lookup_and_report_queries`, `status_reads_obligations_once` |
| 50 | Shared route ownership | `two_owners_block_a_broader_match`, `route_resolution_has_a_bounded_query_count` |

## Limits

The parser supports a small set of direct JSX expressions. It never runs application code.
An unsupported renderer can supply context but cannot predict a result.
A record ID and a link can point to the same item. Argus requires fresh proof when their relationship is unclear.
Cursor continuity covers GraphQL connections using `after` and `pageInfo`. It cannot establish completeness for arbitrary application pagination.
