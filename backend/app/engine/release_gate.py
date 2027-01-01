"""Pure checks for the dry-run boundary. No active release grant or transport."""
import hmac
import json

from . import release_attestation,release_review,privacy_masking,export_codec

MAX_EVIDENCE_AGE=900


class GateDenied(ValueError):
    def __init__(self):
        super().__init__("Release gate unavailable.")


def verify_evidence(secret,review,evidence,current_key,now):
    """Reverify original signed challenge at its durable acceptance time.

    A separate short evidence freshness window applies to this dry run.
    The deployment's current reviewer key must match the stored key.
    """
    try:
        if (review["status"]!="proposed" or evidence["org_id"]!=review["org_id"]
            or evidence["job_id"]!=review["job_id"] or evidence["revision"]!=review["revision"]
            or evidence["proposer_id"]!=review["actor_id"]
            or evidence["reviewer_id"]==review["actor_id"]
            or not hmac.compare_digest(bytes(evidence["reviewer_public_key"]),current_key)
            or evidence["attested_at"].tzinfo is None):
            raise GateDenied()
        signed_at=int(evidence["attested_at"].timestamp())
        if not 0<=now-signed_at<MAX_EVIDENCE_AGE:
            raise GateDenied()
        release_attestation.verify(secret,review,evidence["reviewer_id"],current_key,
            release_attestation.encode(bytes(evidence["challenge"])),
            release_attestation.encode(bytes(evidence["signature"])),signed_at)
    except (ValueError,TypeError,KeyError,AttributeError,OverflowError,OSError):
        raise GateDenied() from None


def evaluate(payload,assessment,review):
    """Exercise reviewed numeric candidates with stricter constant masks.

    The signed proposal is NOT approval for raw numbers. A local test
    projection is immediately discarded, even when every check succeeds.
    Only a coarse private decision is returned; no shape, digest or data.
    """
    try:
        positions=release_review.candidate_positions(payload,assessment,
                    tuple(review["output_positions"]),review["request_row_cardinality"])
        projection=privacy_masking.transform_result(payload,assessment,
              privacy_masking.MaskingPolicy(mask_positions=positions,
                  permit_row_cardinality=review["request_row_cardinality"]))
        if json.loads(projection.body)["status"]=="masked_local":
            return "dry_run_passed"
    except (release_review.ReviewDenied,export_codec.ExportError,ValueError,TypeError,KeyError):
        pass
    return "withheld"
