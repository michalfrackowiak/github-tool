# Graph Report - github-tool  (2026-12-05)

## Corpus Check
- cluster-only mode — file stats not available

## Summary
- 2128 nodes · 6321 edges · 90 communities (76 shown, 14 thin omitted)
- Extraction: 87% EXTRACTED · 13% INFERRED · 0% AMBIGUOUS · INFERRED: 852 edges (avg confidence: 0.87)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `dd70da6b`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- Community 0
- Community 1
- Community 2
- Community 3
- Community 4
- Community 5
- Community 6
- Community 7
- Community 8
- Community 9
- Community 10
- Community 11
- Community 12
- Community 13
- Community 14
- Community 15
- Community 16
- Community 17
- Community 18
- Community 19
- Community 20
- Community 21
- Community 22
- Community 23
- Community 24
- Community 25
- Community 26
- Community 27
- Community 28
- Community 29
- Community 30
- Community 31
- Community 32
- Community 33
- Community 34
- Community 35
- Community 36
- Community 37
- Community 38
- Community 39
- Community 40
- Community 41
- Community 42
- Community 43
- Community 44
- Community 45
- Community 46
- Community 47
- Community 48
- Community 49
- Community 50
- Community 51
- Community 52
- Community 53
- Community 54
- Community 55
- Community 56
- Community 57
- Community 58
- Community 59
- Community 60
- Community 61
- Community 62
- Community 63
- Community 64
- Community 65
- Community 66
- Community 67
- Community 68
- Community 69
- Community 70
- Community 71
- Community 72
- Community 73
- Community 74
- Community 75
- Community 76
- Community 77
- Community 78
- Community 79
- Community 80
- Community 81
- Community 82
- Community 83
- Community 86
- Community 87
- Community 89

## God Nodes (most connected - your core abstractions)
1. `Database` - 179 edges
2. `FakeClient` - 138 edges
3. `create_app()` - 132 edges
4. `utc_today()` - 81 edges
5. `Repo` - 73 edges
6. `main()` - 73 edges
7. `StarDay` - 66 edges
8. `make_repo()` - 59 edges
9. `Settings` - 46 edges
10. `get_trending()` - 45 edges

## Surprising Connections (you probably didn't know these)
- `runner()` --calls--> `run_crawl_job()`  [INFERRED]
  tests/test_web.py → github_tool/web/crawl.py
- `FakeClient` --uses--> `RateLimit`  [INFERRED]
  tests/test_web.py → github_tool/models.py
- `FakeClient` --uses--> `ReadmeResult`  [INFERRED]
  tests/test_web.py → github_tool/models.py
- `FakeClient` --uses--> `Repo`  [INFERRED]
  tests/test_web.py → github_tool/models.py
- `FakeClient` --uses--> `SearchPage`  [INFERRED]
  tests/test_web.py → github_tool/models.py

## Import Cycles
- None detected.

## Communities (90 total, 14 thin omitted)

### Community 0 - "Community 0"
Cohesion: 0.07
Nodes (43): _candidates(), _category_value(), compute_hf_row(), hf_boards(), hf_index_summary(), hf_trends(), iter_counter_labels(), _parse_date() (+35 more)

### Community 1 - "Community 1"
Cohesion: 0.05
Nodes (60): crawl_job_status(), FakeClient, _finished_crawl_job(), _nav_link(), test_api_search_multi_language_shows_per_language_breakdown(), test_api_search_returns_and_stores_repo(), test_crawl_auto_refresh_is_in_document_head(), test_crawl_button_is_single_flight() (+52 more)

### Community 2 - "Community 2"
Cohesion: 0.06
Nodes (53): _build_llm_prompt(), _clean_command_line(), _coerce_confidence(), _coerce_int(), _coerce_optional_number(), _command_type(), _dedupe(), _detect_os() (+45 more)

### Community 3 - "Community 3"
Cohesion: 0.09
Nodes (56): get_trending(), language_matrix(), leaderboards(), test_get_trending_does_not_open_a_connection_per_repo(), make_repo(), seed_daily(), seed_week(), test_candidate_and_trending_filters() (+48 more)

### Community 4 - "Community 4"
Cohesion: 0.05
Nodes (32): configured_port(), free_port(), _load_app(), load_gh_token(), main(), _open_browser(), main(), benchmark() (+24 more)

### Community 5 - "Community 5"
Cohesion: 0.05
Nodes (45): main(), _seed_decaying_index(), _seed_keyword_rankings(), _seed_leaderboards(), test_cli_keyword_rankings_empty_index_recommends_a_crawl(), test_cli_keyword_rankings_json_matches_the_web_export(), test_cli_keyword_rankings_rejects_unknown_period(), test_cli_keyword_rankings_tables_group_by_period() (+37 more)

### Community 6 - "Community 6"
Cohesion: 0.06
Nodes (44): compose_query(), _created_bounds(), _created_qualifier(), plan_keyword(), plan_slices(), build(), count(), count_fn() (+36 more)

### Community 7 - "Community 7"
Cohesion: 0.07
Nodes (15): _iso_now(), seed(), test_claim_reaps_stale_job_before_checking_single_flight(), test_crawl_job_claim_is_single_flight_and_updates(), test_extraction_tables_replace_get_and_mark_status(), test_http_cache_round_trip(), test_saved_searches_upsert_list_delete(), test_search_history_is_separate_from_named_saves() (+7 more)

### Community 8 - "Community 8"
Cohesion: 0.07
Nodes (19): Database, _hf_windows_from_rows(), utc_today(), test_cli_keyword_rankings_names_the_filters_on_a_populated_index(), test_cli_languages_empty_matrix_distinguishes_index_from_filters(), test_cli_leaderboards_empty_index_says_no_repos_match_filters(), test_languages_command_prints_the_matrix(), test_languages_json_matches_the_web_export() (+11 more)

### Community 9 - "Community 9"
Cohesion: 0.09
Nodes (32): ad_hoc_keyword(), Keyword, resolve_keyword(), _date_threshold(), generate_links(), generate_links_for_term(), github_search_url(), oss_insight_url() (+24 more)

### Community 10 - "Community 10"
Cohesion: 0.09
Nodes (28): create_app(), handle_github_error(), handle_invalid_export_param(), NoCallsClient, test_active_within_filters_stale_repos(), test_crawler_written_hash_does_not_suppress_first_extraction(), test_decaying_only_ranks_repos_that_actually_lost_stars(), test_empty_trend_exports_use_trend_columns() (+20 more)

### Community 11 - "Community 11"
Cohesion: 0.12
Nodes (25): build_client(), hf_settings(), load_fixture(), test_429_without_retry_after_uses_the_ratelimit_reset(), test_bearer_header_is_sent_only_when_a_token_is_configured(), test_etag_cache_304_returns_the_cached_listing(), test_list_datasets_uses_the_dataset_endpoint(), test_list_models_sends_kind_sort_direction_and_limit() (+17 more)

### Community 12 - "Community 12"
Cohesion: 0.08
Nodes (18): _repo(), test_add_watch_without_a_note_keeps_the_existing_note(), test_count_fts_matches_honours_browse_filters(), test_export_rows_by_ids_preserves_requested_order(), test_export_rows_filters(), test_fts_handles_quotes_and_punctuation(), test_fts_search_by_readme_and_description(), test_initialize_is_idempotent_and_sets_version() (+10 more)

### Community 13 - "Community 13"
Cohesion: 0.09
Nodes (7): build_search_query(), GitHubClient, _retry_after_seconds(), test_github_trending_repos_uses_expected_url(), handler(), test_parse_trending_html_deduplicates_owner_repo_links(), test_repo_root_files_filters_non_files_and_404()

### Community 14 - "Community 14"
Cohesion: 0.08
Nodes (16): _body_text(), cached_view_response(), CacheEntry, canonical_url(), _etag_matches(), _finalize(), _inject_stamp(), stamp_html() (+8 more)

### Community 15 - "Community 15"
Cohesion: 0.11
Nodes (24): _clip(), cmd_keywords(), cmd_watch(), _compare_export_rows(), _hf_board_rows(), _indent(), _keyword_ranking_export_rows(), _language_matrix_export_rows() (+16 more)

### Community 16 - "Community 16"
Cohesion: 0.10
Nodes (21): GitHubError, GitHubNotFound, OfflineError, build_client(), load_fixture(), test_etag_cache_304_returns_cached_items(), test_graphql_errors_raise(), test_graphql_repo_stats_batches_and_parses() (+13 more)

### Community 17 - "Community 17"
Cohesion: 0.09
Nodes (16): keyword_map_document(), write_keyword_map(), check_link(), check_star_history(), main(), test_committed_keyword_map_is_not_stale(), test_keyword_map_document_shape(), test_profile_steering_defaults_are_json_serializable() (+8 more)

### Community 18 - "Community 18"
Cohesion: 0.12
Nodes (19): Repo, backfill_star_history(), candidate_repos(), _candidates(), compare_window(), compute_trend_row(), _digest_gain(), _ineligible() (+11 more)

### Community 19 - "Community 19"
Cohesion: 0.18
Nodes (28): build_parser(), _client(), cmd_backfill(), cmd_cache_clear(), cmd_compare(), cmd_crawl(), cmd_export(), cmd_extract() (+20 more)

### Community 20 - "Community 20"
Cohesion: 0.21
Nodes (23): Crawler, ReadmeResult, FakeClient, make_repo(), one_slice(), seed_run(), test_a_resumed_run_keeps_the_steering_it_started_with(), test_best_match_order_omits_the_sort_parameter() (+15 more)

### Community 21 - "Community 21"
Cohesion: 0.14
Nodes (20): make_hf_repo(), test_bulk_hf_windows_covers_every_counter_from_one_pass(), test_bulk_hf_windows_matches_the_single_repo_read(), test_counts_by_kind_summarises_the_index(), test_github_links_are_case_insensitive_on_lookup(), test_hf_daily_day_count_reports_stored_coverage(), test_hf_daily_rows_are_ordered_and_bounded_by_the_window(), test_hf_fts_is_kept_in_sync_by_the_triggers() (+12 more)

### Community 22 - "Community 22"
Cohesion: 0.17
Nodes (21): _export_rows(), keywords_page(), languages_view(), leaderboards_page(), _export_compare_view(), _export_hf_view(), _export_keywords_view(), _export_languages_view() (+13 more)

### Community 23 - "Community 23"
Cohesion: 0.06
Nodes (23): _plain_text(), test_api_search_empty_state_offers_a_local_crawl(), test_home_keyword_stat_is_labelled_honestly(), test_keywords_export_refuses_an_unknown_period(), test_keywords_page_accepts_any_typed_term(), test_keywords_page_empty_states_name_the_real_reason(), test_keywords_page_grid_links_every_predefined_keyword_with_its_indexed_count(), test_keywords_page_grid_states_an_unfiltered_count() (+15 more)

### Community 24 - "Community 24"
Cohesion: 0.10
Nodes (5): Settings, _utc_now(), HuggingFaceError, HuggingFaceNotFound, model_card()

### Community 25 - "Community 25"
Cohesion: 0.11
Nodes (19): StarDay, test_trends_feed_url_matches_the_web_autodiscovery_link(), test_star_daily_upsert_and_inclusive_window(), test_bulk_trend_windows_matches_single_repo_results(), test_cli_and_web_trend_export_rows_agree_column_for_column(), test_incomplete_window_has_no_growth_or_acceleration(), test_partial_daily_data_is_not_a_complete_window(), test_watchlist_digest_same_day_rerun_reports_zero_complete() (+11 more)

### Community 26 - "Community 26"
Cohesion: 0.12
Nodes (19): _bare_pair(), CardLink, _front_matter(), link_repo_from_card(), normalise_github_url(), parse_github_repo(), _without_images(), test_a_bare_url_is_a_match() (+11 more)

### Community 27 - "Community 27"
Cohesion: 0.07
Nodes (7): _ExplodingClient, hf(), _seed(), test_hf_export_carries_only_params_the_export_implements(), test_hf_index_empty_recommends_a_fetch(), test_hf_index_without_snapshots_says_so(), test_hf_routes_never_touch_a_client()

### Community 28 - "Community 28"
Cohesion: 0.08
Nodes (13): _client(), _crawl_outcome(), crawl_page(), render(), repo_page(), _language_matrix_display(), _leaderboard_export_rows(), _parse_iso_timestamp() (+5 more)

### Community 29 - "Community 29"
Cohesion: 0.10
Nodes (8): _parse_date(), _windows_from_rows(), _graphql_id_to_int(), HFDay, parse_datetime(), db(), settings(), today()

### Community 30 - "Community 30"
Cohesion: 0.11
Nodes (8): parse_iso_date(), run_watchlist_digest(), start_crawl(), CrawlRequest, run_crawl_job(), utc_now(), test_parse_iso_date_rejects_a_malformed_date(), test_crawl_request_is_typed_and_curated()

### Community 31 - "Community 31"
Cohesion: 0.11
Nodes (7): _atom(), _stored_day(), trend_entry_id(), TrendFilters, trends_feed_xml(), test_trends_feed_entry_ids_are_rfc8141_urns(), test_trends_feed_updated_without_snapshots_comes_from_stored_data()

### Community 32 - "Community 32"
Cohesion: 0.19
Nodes (16): _clean(), _csv_safe(), _md_cell(), to_csv(), to_markdown(), write_export(), sample_rows(), test_csv_empty_rows_uses_default_header() (+8 more)

### Community 33 - "Community 33"
Cohesion: 0.14
Nodes (25): _context(), _cached_view(), compare_view(), render(), export_csv(), render(), export_json(), render() (+17 more)

### Community 34 - "Community 34"
Cohesion: 0.14
Nodes (3): HuggingFaceClient, _rate_limit_from_headers(), validate_repo_id()

### Community 35 - "Community 35"
Cohesion: 0.16
Nodes (5): _Stats, test_plan_profile_creates_and_persists_slices(), test_crawl_run_lifecycle(), test_resume_after_final_page_checkpoint_finalizes_slice(), test_crawl_completion_invalidates()

### Community 36 - "Community 36"
Cohesion: 0.15
Nodes (10): _counter_payload(), hf_counter_gains(), hf_counter_series(), hf_day_bounds(), hf_gain(), _parse_date(), snapshot_hf_counters(), _today() (+2 more)

### Community 37 - "Community 37"
Cohesion: 0.15
Nodes (11): OssInsightResult, discover_hints(), BrokenStatsClient, FakeHintClient, test_discover_hints_can_limit_sources(), test_discover_hints_swallows_repo_stats_failures(), test_discover_hints_uses_trending_when_oss_is_unavailable(), FakeHintsClient (+3 more)

### Community 38 - "Community 38"
Cohesion: 0.14
Nodes (11): TrendRow, _language_percentiles(), _leaderboard_groups(), test_incomplete_windows_sort_below_complete_windows(), row(), test_window_derived_metrics_follow_selected_window(), test_cooling_for_needs_a_peak_a_reversal_and_a_full_window(), row() (+3 more)

### Community 39 - "Community 39"
Cohesion: 0.15
Nodes (8): count_call_caps(), keyword_variants(), projected_count_calls(), CrawlProfile, test_a_run_level_count_budget_bounds_the_planning_calls(), test_keyword_weights_order_and_budget_the_keywords(), share(), test_language_budget_caps_in_declaration_order()

### Community 40 - "Community 40"
Cohesion: 0.14
Nodes (14): star_gain(), watchlist_digest(), test_stale_snapshot_is_not_reported_as_recent_gain(), test_star_gain_falls_back_to_snapshots(), test_star_gain_without_data(), test_watchlist_digest_accepts_injected_series(), test_watchlist_digest_baseline_reports_only_new_gains(), test_watchlist_digest_exemption_boundary_created_on_window_start() (+6 more)

### Community 41 - "Community 41"
Cohesion: 0.16
Nodes (8): HFListPage, RateLimit, SearchPage, FakeClient, test_hf_fetch_stores_the_listing(), fake_list(), test_api_single_language_search_reports_total_matches(), search_repositories()

### Community 42 - "Community 42"
Cohesion: 0.12
Nodes (14): ExplodingClient, _feed_entries(), _seed_feed_repos(), test_crawl_runner_exception_marks_job_failed(), boom(), test_missing_repo_offline_returns_404(), test_offline_local_search_never_calls_client(), test_trends_feed_is_stable_across_identical_renders() (+6 more)

### Community 43 - "Community 43"
Cohesion: 0.11
Nodes (3): test_clear_drops_view_class_only(), test_prewarm_does_not_block_startup(), test_stamp_is_injected_once_and_escaped()

### Community 44 - "Community 44"
Cohesion: 0.11
Nodes (18): jobs, test, name, on, pull_request, push, branches, branches (+10 more)

### Community 45 - "Community 45"
Cohesion: 0.13
Nodes (12): ai_query_count(), planned_rows(), test_a_compact_iso_date_is_refused(), test_crawl_dry_run_prints_the_steered_queries_and_makes_no_request(), no_client(), test_crawl_plan_only_shows_the_steering_and_the_slice_cap(), test_crawl_rejects_a_ceiling_below_the_floor(), test_crawl_rejects_a_malformed_recency_date() (+4 more)

### Community 46 - "Community 46"
Cohesion: 0.20
Nodes (9): configure_logging(), redact(), RedactFilter, _clear_tool_handlers(), test_configure_logging_is_idempotent(), test_redact_filter_sanitises_record_including_args(), test_redact_removes_authorization_bearer_values(), test_redact_removes_explicit_token() (+1 more)

### Community 47 - "Community 47"
Cohesion: 0.12
Nodes (4): test_a_name_similarity_is_never_promoted_to_a_link(), test_hf_repo_remembers_the_explicit_github_link(), test_hf_repos_have_a_unique_id_per_kind(), test_linking_an_unknown_hf_repo_is_a_no_op()

### Community 48 - "Community 48"
Cohesion: 0.17
Nodes (11): get_keyword(), search_page(), visible(), _fts_pool(), _local_match_count(), _local_search_repos(), _readme_match_repos(), _readme_matches() (+3 more)

### Community 49 - "Community 49"
Cohesion: 0.17
Nodes (8): link_indexed_repos(), make_hf_repo(), test_a_missing_card_stores_nothing(), test_link_indexed_repos_can_be_scoped_to_ids_and_kind(), test_link_indexed_repos_counts_linked_unlinked_and_errors(), test_link_repo_from_card_stores_the_declared_repo(), test_no_link_is_stored_when_the_card_names_none(), test_the_live_client_is_used_for_the_card_read()

### Community 50 - "Community 50"
Cohesion: 0.15
Nodes (7): _keyword_row(), _keyword_section(), _seed_keyword_rankings(), test_keywords_export_matches_the_page_rows(), test_keywords_page_and_export_rank_from_one_engine_call(), test_keywords_page_carries_only_params_its_export_implements(), test_keywords_page_ranks_keywords_by_gain_for_each_period()

### Community 51 - "Community 51"
Cohesion: 0.13
Nodes (10): _seed_watch_web(), test_run_digest_renders_the_gains_it_measured(), test_search_rows_carry_watch_buttons(), test_watch_and_unwatch_roundtrip_from_repo_and_trends(), test_watch_buttons_never_follow_an_offsite_back_link(), test_watch_unknown_repo_surfaces_the_local_index_error(), test_watchlist_export_refuses_an_unparseable_baseline(), test_watchlist_export_rows_match_the_page() (+2 more)

### Community 52 - "Community 52"
Cohesion: 0.18
Nodes (8): CrawlSummary, test_crawl_button_runs_crawler_and_persists_repos(), run(), runner(), test_crawl_form_round_trips_every_steering_field(), run(), test_crawl_job_phase_advances(), run()

### Community 53 - "Community 53"
Cohesion: 0.19
Nodes (3): _gated_value(), _int_or_none(), _int_or_zero()

### Community 54 - "Community 54"
Cohesion: 0.25
Nodes (6): _assert_visible(), LocalServer, main(), _report(), _run_step(), Step

### Community 55 - "Community 55"
Cohesion: 0.24
Nodes (6): cmd_search(), _clean(), normalize_search_params(), record_best_effort(), test_normalize_accepts_cli_style_flags_and_ignores_invalid_numbers(), test_normalize_keeps_replayable_values_only()

### Community 56 - "Community 56"
Cohesion: 0.17
Nodes (6): CrawlOptions, _iso(), test_crawl_options_refuse_nonsense_steering(), test_each_order_maps_to_one_rest_sort_pair(), test_graphql_discovery_has_no_sort_knob_and_ignores_the_order(), graphql_run()

### Community 57 - "Community 57"
Cohesion: 0.24
Nodes (6): render_schedule(), test_cron_format_contains_all_jobs(), test_github_actions_uses_secret_and_warns_about_builtin_token(), test_root_is_resolved(), test_systemd_format(), test_unknown_format_raises()

### Community 58 - "Community 58"
Cohesion: 0.19
Nodes (7): trends_feed(), _hf_view_error(), _invalid_choice(), _invalid_choice_message(), _invalid_leaderboard_param(), parse_trend_filters(), _trend_param_error()

### Community 59 - "Community 59"
Cohesion: 0.15
Nodes (11): _seed_phase14(), test_trends_breakout_ceiling_drops_larger_repos(), test_trends_decaying_sort_shows_a_signed_loss(), test_trends_export_carries_the_language_percentile(), test_trends_page_shows_the_language_percentile_column(), test_views_carry_only_params_their_exports_implement(), test_views_compare_puts_gainers_beside_decliners(), test_views_exports_match_their_pages() (+3 more)

### Community 60 - "Community 60"
Cohesion: 0.17
Nodes (11): args, entry, id, language, name, pass_filenames, stages, repos (+3 more)

### Community 61 - "Community 61"
Cohesion: 0.18
Nodes (4): _seed_watch_index(), test_watch_digest_json_matches_the_web_export(), test_watch_digest_rebaselines_on_reset(), test_watchlist_state_roundtrip()

### Community 62 - "Community 62"
Cohesion: 0.22
Nodes (6): test_snapshot_fallback_and_count(), FakeSnapshotClient, test_take_snapshots_batches_and_stores(), test_take_snapshots_drops_repos_github_can_no_longer_resolve(), test_take_snapshots_ignores_missing_repos_and_duplicates(), VanishingRepoClient

### Community 63 - "Community 63"
Cohesion: 0.24
Nodes (6): valid_counters(), hf_repo_page(), hf_trends_page(), render(), _hf_counter_param(), _parse_hf_date()

### Community 64 - "Community 64"
Cohesion: 0.25
Nodes (6): _hf_browse_parser(), cmd_hf_fetch_generic(), cmd_hf_list(), _hf_fetch_into_index(), _hf_trend_rows(), validate_kind()

### Community 65 - "Community 65"
Cohesion: 0.22
Nodes (6): cmd_trends(), _hf_periods(), _trend_export_rows(), _velocity_cell(), _window_days(), _window_qualifier()

### Community 66 - "Community 66"
Cohesion: 0.22
Nodes (5): prewarm(), prewarm_in_background(), target(), prewarm_urls(), test_prewarm_populates_the_hot_set()

### Community 67 - "Community 67"
Cohesion: 0.22
Nodes (7): _seed_leaderboard_index(), test_leaderboards_export_carries_the_page_filters(), test_leaderboards_export_matches_the_page_rows(), test_leaderboards_keyword_boards_carry_a_language_column(), test_leaderboards_language_boards_have_no_language_column(), test_leaderboards_page_shows_pool_size_and_one_table_per_period(), test_leaderboards_top_is_bounded()

### Community 68 - "Community 68"
Cohesion: 0.29
Nodes (5): FailingClient, test_failed_api_search_still_creates_history(), test_save_panel_is_hidden_when_api_search_fails(), test_search_page_says_the_search_was_recorded(), test_web_search_auto_saves_replayable_history()

### Community 69 - "Community 69"
Cohesion: 0.33
Nodes (3): _leaderboard_sections(), entries_for(), test_empty_keyword_board_distinguishes_no_index_from_filtered_out()

### Community 70 - "Community 70"
Cohesion: 0.50
Nodes (4): cmd_languages(), _keyword_ranking_periods(), _leaderboard_periods(), _period_key()

### Community 74 - "Community 74"
Cohesion: 0.40
Nodes (3): _seed_keyword_rankings(), test_keyword_rankings_aggregates_gain_per_keyword_and_period(), test_keyword_rankings_averages_the_repos_the_floor_kept()

### Community 76 - "Community 76"
Cohesion: 0.50
Nodes (3): render(), _keyword_sections(), _langs()

### Community 77 - "Community 77"
Cohesion: 0.50
Nodes (3): unwatch_repo(), watch_repo(), _safe_back()

### Community 78 - "Community 78"
Cohesion: 0.50
Nodes (3): FakeBackfillClient, test_backfill_counts_errors_and_keeps_going(), test_backfill_skips_ineligible_and_reports_progress()

### Community 79 - "Community 79"
Cohesion: 0.50
Nodes (3): _seed_complete_and_partial(), test_trends_complete_toggle_drops_partial_rows(), test_trends_complete_toggle_rides_into_the_export()

## Knowledge Gaps
- **1 isolated node(s):** `github-tool`
  These have ≤1 connection - possible missing edges. (Counts symbols only; 655 node(s) total have ≤1 connection when file, concept and rationale nodes are included.)
- **14 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `Database` connect `Community 8` to `Community 0`, `Community 1`, `Community 2`, `Community 3`, `Community 5`, `Community 7`, `Community 10`, `Community 12`, `Community 14`, `Community 15`, `Community 18`, `Community 19`, `Community 20`, `Community 21`, `Community 22`, `Community 24`, `Community 25`, `Community 28`, `Community 29`, `Community 30`, `Community 35`, `Community 40`, `Community 41`, `Community 43`, `Community 47`, `Community 49`, `Community 51`, `Community 54`, `Community 56`, `Community 61`, `Community 62`, `Community 68`, `Community 69`, `Community 71`, `Community 75`, `Community 82`, `Community 85`?**
  _High betweenness centrality (0.149) - this node is a cross-community bridge._
- **Are the 19 inferred relationships involving `Database` (e.g. with `_client()` and `_hf_client()`) actually correct?**
  _`Database` has 19 INFERRED edges - model-reasoned connections that need verification._
- **What connects `github-tool` to the rest of the system?**
  _1 weakly-connected nodes found - possible missing edges._
- **Should `Community 0` be split into smaller, more focused modules?**
  _Cohesion score 0.0670886075949367 - nodes in this community are weakly interconnected._
- **Why does `create_app()` connect `Community 10` to `Community 0`, `Community 1`, `Community 2`, `Community 3`, `Community 4`, `Community 5`, `Community 7`, `Community 8`, `Community 9`, `Community 14`, `Community 15`, `Community 16`, `Community 18`, `Community 19`, `Community 22`, `Community 24`, `Community 25`, `Community 27`, `Community 28`, `Community 30`, `Community 31`, `Community 32`, `Community 33`, `Community 36`, `Community 38`, `Community 40`, `Community 43`, `Community 48`, `Community 51`, `Community 54`, `Community 55`, `Community 58`, `Community 61`, `Community 63`, `Community 65`, `Community 66`, `Community 77`, `Community 82`, `Community 83`?**
  _High betweenness centrality (0.102) - this node is a cross-community bridge._
- **Are the 4 inferred relationships involving `FakeClient` (e.g. with `RateLimit` and `ReadmeResult`) actually correct?**
  _`FakeClient` has 4 INFERRED edges - model-reasoned connections that need verification._
- **Should `Community 1` be split into smaller, more focused modules?**
  _Cohesion score 0.04750512645249488 - nodes in this community are weakly interconnected._