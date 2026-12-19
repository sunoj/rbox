# Text columns for fleet list/status and panel views: holder, idle and probe-age cells.
# Pure formatting over fleet BoxStatus/Holder records; depends on reachability for probe ages.
from rbox import reachability
from rbox.fleet import BoxStatus, Holder


def idle_column(holder: Holder | None) -> str:
    if holder is None:
        return "-"
    return "unknown" if holder.idle_s is None else f"{holder.idle_s}s"


def holder_column(sample: BoxStatus) -> str:
    return " | ".join(f"slot {h.slot}: {h.kind} {h.job} {h.repo} {h.age_s}s; idle {idle_column(h)}"
                      for h in sample.holders or ())


def age_column(sample: BoxStatus) -> str:
    age = reachability.age(sample.probe_at)
    cached = ("" if sample.peer_cache_age_s is None
              else f" (peer map from cache, age {sample.peer_cache_age_s:.0f}s)")
    return ("?" if age is None else f"{age:.1f}s") + cached


def free_column(sample: BoxStatus) -> str:
    if sample.free_gib is None:
        return "? ? ? ? ? ?"
    holder = sample.holder or Holder("-", "-", 0)
    inodes = "" if sample.free_inodes is None else f"(inodes:{sample.free_inodes})"
    return (f"{sample.free_gib:.1f}GiB{inodes} {holder.job} {holder.repo} "
            f"{holder.age_s}s {idle_column(sample.holder)} {sample.waiting}" +
            (f" slots {sample.free_slots}/{sample.slots} free; {holder_column(sample)}"
             if sample.slots is not None else ""))
