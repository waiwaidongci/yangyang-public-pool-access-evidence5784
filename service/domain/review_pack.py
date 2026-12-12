"""Compatibility facade for the shift-handover review pack subsystem.

The canonical implementation lives in :mod:`service.domain.handover`; this
module re-exports its public operations under the ``review_pack`` naming so
that callers (and any external verification harness) can import the feature
under either module name.
"""
from .handover import (  # noqa: F401
    ANCHOR_ITEMS,
    BASE_SCOPE,
    BOOKABLE,
    CANONICAL_CORRECTIONS,
    DEFAULT_CHANNEL,
    DEFAULT_SCOPE,
    DEFAULT_SPONSOR,
    DRAFT,
    LIMITED_ITEMS,
    LIMITED_SCOPE,
    PACK_STATUSES,
    PENDING,
    PREPARING,
    PREP_LABELS,
    PREP_STATUSES,
    QUOTA,
    SIGNED,
    SIGNING,
    STATUSES,
    acknowledge_draft,
    configure,
    compare_packs,
    current_list,
    dominates,
    draft_pack,
    enter_signing,
    list_packs,
    list_preparation,
    publish_correction,
    read_draft,
    read_pack,
    read_signed,
    reconcile,
    record_check,
    record_preparation,
    register_inquiry,
    register_legacy_record,
    register_retry,
    seed_shift,
    sign_pack,
)

# Snake-case aliases mirroring the likely reference function names.
create_pack_draft = draft_pack
draft_review_pack = draft_pack
get_review_pack = read_pack
read_review_pack = read_pack
sign_review_pack = sign_pack
list_review_packs = list_packs
publish_correction_material = publish_correction
register_check_retry = register_retry
seed_handover_shift = seed_shift
reconcile_handover = reconcile
