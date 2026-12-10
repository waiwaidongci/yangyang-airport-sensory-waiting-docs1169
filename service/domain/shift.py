"""Compatibility entry point; implementation in board_verification."""
from .board_verification import *  # noqa: F401,F403
from .board_verification import (  # noqa: F401
    ACTIONS, configure, normalize_draft, normalize_board_draft,
    compute_catalog, build_plan, plan, plan_board_verification,
    parse_caps, select_strategy, select_question_strategy, enumerate_trees,
    enumerate_decision_trees, build_decision_trees, tree_depths,
    tree_path_for_truth, replay_tree, replay_question_tree, resolve_action,
    stage_draft, stage_board_copy_draft, schedule_shift,
    schedule_board_verification, next_question, next_board_question,
    submit_report, submit_board_report, publish, publish_verified_board_set,
    query_current, query_current_board_notices, record_callback,
    record_late_board_callback, get_shift, get_verification_shift,
    list_drafts, list_shifts, simulate, simulate_board_verification,
)
