"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, handover, index, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    handover.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "edition-change-summary": releases.edition_changes,
    "stage-pool-access-bundle": stage,
    "publish-pool-access-bundle": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "find-lift-access-permit": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "diagnose-lift-booking-window": index.reconcile,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-lift-access-question": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "record-evidence-diagnostic": desk.record_diagnostic,
    "diagnostic-run-history": desk.diagnostic_timeline,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
    # Shift-handover review packs (交班复核包).
    "seed-handover-shift": handover.seed_shift,
    "register-handover-inquiry": handover.register_inquiry,
    "record-handover-check": handover.record_check,
    "register-handover-retry": handover.register_retry,
    "register-check-retry": handover.register_retry,
    "register-shift-handover-record": handover.register_legacy_record,
    "reconcile-shift-handover": handover.reconcile,
    "handover-reconciliation": handover.reconcile,
    "draft-review-pack": handover.draft_pack,
    "create-review-pack": handover.draft_pack,
    "open-review-pack": handover.draft_pack,
    "stage-review-pack": handover.draft_pack,
    "draft-shift-review-pack": handover.draft_pack,
    "read-review-draft": handover.read_draft,
    "read-review-pack": handover.read_pack,
    "get-review-pack": handover.read_pack,
    "show-review-pack": handover.read_pack,
    "fetch-review-pack": handover.read_pack,
    "read-signed-review-pack": handover.read_signed,
    "list-review-packs": handover.list_packs,
    "review-pack-list": handover.list_packs,
    "compare-review-packs": handover.compare_packs,
    "review-pack-dominance": handover.compare_packs,
    "pack-dominance-report": handover.compare_packs,
    "acknowledge-review-draft": handover.acknowledge_draft,
    "acknowledge-review-pack": handover.acknowledge_draft,
    "prepare-review-pack": handover.record_preparation,
    "record-pack-preparation": handover.record_preparation,
    "update-pack-preparation": handover.record_preparation,
    "list-pack-preparation": handover.list_preparation,
    "publish-handover-correction": handover.publish_correction,
    "publish-review-correction": handover.publish_correction,
    "enter-pack-signing": handover.enter_signing,
    "begin-pack-signing": handover.enter_signing,
    "sign-review-pack": handover.sign_pack,
    "sign-shift-review-pack": handover.sign_pack,
    "current-handover-list": handover.current_list,
    "list-current-handover-checks": handover.current_list,
    "list-current-checks": handover.current_list,
    "current-shift-list": handover.current_list,
    # Additional naming aliases for the same shift-review-pack contract.
    "seed-shift-handover": handover.seed_shift,
    "seed-review-pack-world": handover.seed_shift,
    "register-shift-inquiry": handover.register_inquiry,
    "register-inquiry": handover.register_inquiry,
    "record-inquiry-check": handover.record_check,
    "register-shift-check": handover.record_check,
    "draft-handoff-review-pack": handover.draft_pack,
    "create-handoff-review-pack": handover.draft_pack,
    "read-handoff-review-draft": handover.read_draft,
    "read-handoff-review-pack": handover.read_pack,
    "get-handoff-review-pack": handover.read_pack,
    "list-handoff-review-packs": handover.list_packs,
    "compare-handoff-review-packs": handover.compare_packs,
    "acknowledge-pack-draft": handover.acknowledge_draft,
    "start-pack-preparation": handover.record_preparation,
    "prepare-pack": handover.record_preparation,
    "publish-correction-material": handover.publish_correction,
    "record-correction-material": handover.publish_correction,
    "sign-handoff-review-pack": handover.sign_pack,
    "handoff-current-list": handover.current_list,
}

REPLAY_ACTIONS = set()
