"""Importer for JSONL event files: one EVENT-schema dict per line.

Expected schema (see averth.importers.common for the full definition):

    {"type": "start", "case_id": "CASE-1"}

    {"type": "model", "case_id": "CASE-1", "provider": "openai",
     "model": "gpt-5-nano", "input_tokens": 1200, "output_tokens": 300,
     "cached_input_tokens": 800, "branch": "research"}

    {"type": "tool", "case_id": "CASE-1", "name": "web_search",
     "cost": 0.005, "latency_ms": 320}

    {"type": "retry", "case_id": "CASE-1", "reason": "validation failed",
     "branch": "research"}

    {"type": "escalation", "case_id": "CASE-1", "minutes": 4.5,
     "reason": "low confidence"}

    {"type": "end", "case_id": "CASE-1", "success": true,
     "business_value": 11.20, "reopened": false}

    {"type": "end", "case_id": "CASE-1", "outcome_unknown": true}
    (Wave 5: closes the attempt with no outcome at all — neither a
    success nor a failure. "success" must be absent or false alongside
    "outcome_unknown".)

Field rules, enforced strictly:
  - every line must be a JSON object with a known "type"
  - "case_id" is always required and must be a string
  - "provider" is optional (guessed from the model name when omitted)
  - "tokens_estimated" (model events, optional bool, Wave 5) marks
    token counts estimated by the converter (characters/4 or similar),
    not recorded from a provider response; priced spend on such calls
    is reported as Estimated, never as Priced/recorded
  - "usage_known" (model events, optional bool) states whether the
    event's token counts were actually reported. A model event with
    neither "input_tokens" nor "output_tokens" and no explicit
    "usage_known" is treated as usage_known=false: the call is
    recorded at $0.00 with cost basis "unknown" and flagged in
    missing_usage_models — unknown usage is never presented as a
    measured $0.00 call. Set "usage_known": true explicitly for a
    genuinely zero-token call.
  - numeric fields (input_tokens, output_tokens, cached_input_tokens, cost,
    latency_ms, minutes) must be int/float (not bool), finite, and >= 0;
    business_value must be finite but may be negative
  - cached_input_tokens may not exceed input_tokens
  - "branch" (model, tool, retry events) scopes retry-path waste marking
    to one parallel branch; omit for attempt-global marking. On tool
    events it tags which branch made the call, so retry-path tool spend
    is attributed to the discarded path (an untagged tool step survives
    a branch-scoped retry unmarked).
  - "success", "reopened", "tokens_estimated", "outcome_unknown",
    and "usage_known" must be real booleans, not 0/1
  - unknown keys are rejected
  - a case with no "end" line is auto-ended outcome_unknown (Wave 5):
    a JSONL trace that records model calls but no outcome label is a
    cost-only diagnosis, not a failed run. (Other importers keep the
    historical failed auto-end; see common.events_to_tracker.)

Any violation raises ValueError naming the offending line number.
"""

import json

from .common import events_to_tracker, guess_provider, ledger_from_tracker


def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_num(line_no, ev, field, minimum=0):
    import math
    value = ev[field]
    if not _is_num(value):
        raise ValueError("line %d: %r must be a number, got %r"
                         % (line_no, field, value))
    # C4: NaN/inf would poison the ledger and export invalid JSON
    if not math.isfinite(value):
        raise ValueError("line %d: %r must be finite, got %r"
                         % (line_no, field, value))
    if minimum is not None and value < minimum:
        raise ValueError("line %d: %r must be >= %s, got %r"
                         % (line_no, field, minimum, value))


def _check_bool(line_no, ev, field):
    if type(ev[field]) is not bool:
        raise ValueError("line %d: %r must be true/false, got %r"
                         % (line_no, field, ev[field]))


# type -> (required fields, optional fields, per-type extra checks)
_SPECS = {
    "start": ({"case_id": str}, {}),
    "model": ({"case_id": str, "model": str},
              {"provider": str, "input_tokens": None, "output_tokens": None,
               "cached_input_tokens": None, "branch": str,
               "tokens_estimated": None, "usage_known": None}),
    "tool": ({"case_id": str, "name": str},
             {"cost": None, "latency_ms": None, "branch": str}),
    "retry": ({"case_id": str}, {"reason": str, "branch": str}),
    "escalation": ({"case_id": str, "minutes": None}, {"reason": str}),
    # Wave 5: "success" is optional on "end" — an outcome_unknown end
    # carries no success claim at all, and events_to_tracker defaults
    # a missing success to False (forced False for unknown outcomes).
    "end": ({"case_id": str},
            {"success": None, "business_value": None, "reopened": None,
             "outcome_unknown": None}),
}

_NUM_FIELDS = {"input_tokens", "output_tokens", "cached_input_tokens",
               "cost", "latency_ms", "minutes", "business_value"}
# business_value may be negative (a bad outcome can destroy value); every
# other numeric field is a cost/count and must be >= 0.
_NUM_MINIMUM = {"business_value": None}


def _validate(line_no, ev):
    if not isinstance(ev, dict):
        raise ValueError("line %d: expected a JSON object, got %r"
                         % (line_no, ev))
    etype = ev.get("type")
    # H1: the membership test alone raises bare TypeError for unhashable
    # "type" values (e.g. a list); the documented contract is ValueError
    # naming the offending line number.
    if not isinstance(etype, str) or etype not in _SPECS:
        raise ValueError("line %d: unknown event type %r (expected one of %s)"
                         % (line_no, etype, ", ".join(sorted(_SPECS))))
    required, optional = _SPECS[etype]
    for field, ftype in required.items():
        if field not in ev:
            raise ValueError("line %d: %r event missing required field %r"
                             % (line_no, etype, field))
        if ftype is str and not isinstance(ev[field], str):
            raise ValueError("line %d: %r must be a string, got %r"
                             % (line_no, field, ev[field]))
    for field, ftype in optional.items():
        if field in ev and ftype is str and not isinstance(ev[field], str):
            raise ValueError("line %d: %r must be a string, got %r"
                             % (line_no, field, ev[field]))
    for field in _NUM_FIELDS:
        if field in ev:
            _check_num(line_no, ev, field,
                       minimum=_NUM_MINIMUM.get(field, 0))
    if "success" in ev:
        _check_bool(line_no, ev, "success")
    if "reopened" in ev:
        _check_bool(line_no, ev, "reopened")
    if "tokens_estimated" in ev:
        _check_bool(line_no, ev, "tokens_estimated")
    if "usage_known" in ev:
        _check_bool(line_no, ev, "usage_known")
    if "outcome_unknown" in ev:
        _check_bool(line_no, ev, "outcome_unknown")
        if ev["outcome_unknown"] and ev.get("success") is True:
            raise ValueError(
                "line %d: 'outcome_unknown' cannot accompany "
                "'success': true — an unknown outcome is neither a "
                "success nor a failure" % line_no)
    if "cached_input_tokens" in ev and "input_tokens" in ev:
        if ev["cached_input_tokens"] > ev["input_tokens"]:
            raise ValueError(
                "line %d: 'cached_input_tokens' (%r) may not exceed "
                "'input_tokens' (%r)" % (line_no, ev["cached_input_tokens"],
                                         ev["input_tokens"]))
    allowed = set(required) | set(optional) | {"type"}
    extra = set(ev) - allowed
    if extra:
        raise ValueError("line %d: unknown field(s) %s for event type %r"
                         % (line_no, sorted(extra), etype))
    return ev


def load_jsonl(path, agent_name="jsonl-import"):
    """Parse a JSONL event file (strict) and return a sanitized ledger dict.

    Raises ValueError naming the line number of the first invalid line.
    """
    events = []
    with open(path) as f:
        for line_no, line in enumerate(f, start=1):
            if not line.strip():
                continue
            if line.lstrip().startswith("#"):
                # Comment lines carry no events: skipped like the
                # sniffer skips them, so a commented file meters the
                # events it contains instead of failing at parse.
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError("line %d: invalid JSON: %s" % (line_no, exc))
            events.append(_validate(line_no, ev))
    # Missing token fields mean the source reported no usage, not that
    # the call was free: a model event carrying neither token field
    # (and no explicit usage_known claim) is marked usage_known=False,
    # so events_to_tracker records it at $0.00 with cost basis
    # "unknown". The provider:model keys are also flagged on the
    # tracker (the langsmith/langfuse pattern), surfacing in the
    # ledger's missing_usage_models.
    missing_usage = set()
    for ev in events:
        if ev["type"] != "model":
            continue
        if "usage_known" not in ev \
                and "input_tokens" not in ev \
                and "output_tokens" not in ev:
            ev["usage_known"] = False
        if ev.get("usage_known") is False:
            provider = ev.get("provider") or guess_provider(ev["model"])
            missing_usage.add("%s:%s" % (provider, ev["model"]))
    # Wave 5: JSONL auto-end is outcome_unknown, not failed — a case
    # with recorded calls but no outcome label is a cost-only
    # diagnosis, and labelling it failed invented a 100%-burned
    # headline out of missing data.
    tracker = events_to_tracker(agent_name, events, auto_end_unknown=True)
    tracker.missing_usage.update(missing_usage)
    return ledger_from_tracker(tracker)
