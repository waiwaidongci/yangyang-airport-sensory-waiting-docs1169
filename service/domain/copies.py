"""Compatibility entry point for board-copy verification.

The implementation lives in :mod:`service.domain.board_verification`; this
module re-exports its public API so alternate module naming used by operators
and tests keeps working.
"""
from .board_verification import *  # noqa: F401,F403
from .board_verification import (  # noqa: F401
    ACTIONS, ALIASES, CANONICAL_HANDLERS, configure, normalize_draft,
    compute_catalog, build_plan, parse_caps, select_strategy, enumerate_trees,
    tree_depths, tree_path_for_truth, replay_tree, resolve_action,
    stage_draft, plan, schedule_shift, next_question, submit_report, publish,
    query_current, record_callback, get_shift, list_drafts, simulate,
)

__all__ = [name for name in dir() if not name.startswith("_")]
