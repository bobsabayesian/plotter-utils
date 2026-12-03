import copy
import math

import vpype
import vpype_cli

__all__ = ["optimize_document", "optimization_report", "split_into_parts"]


def optimize_document(document, merge=True, sort=True, reloop=True, simplify=True,
                      merge_tolerance="0.1mm", simplify_tolerance="0.05mm"):
    """
    Returns a new vpype.Document with paths merged, reordered and simplified to cut
    pen-up travel and drawing time. The input document is not modified.

    merge     joins paths whose ends are within merge_tolerance (fewer pen lifts)
    sort      reorders paths to shorten pen-up travel
    reloop    starts closed paths at the point nearest the previous path
    simplify  drops points that deviate less than simplify_tolerance
    """
    stages = []
    if merge:
        stages.append(f"linemerge --tolerance {merge_tolerance}")
    if sort:
        stages.append("linesort")
    if reloop:
        stages.append("reloop")
    if simplify:
        stages.append(f"linesimplify --tolerance {simplify_tolerance}")
    if not stages:
        return copy.deepcopy(document)
    # clone() would give an empty document, so deep-copy to leave the input intact
    return vpype_cli.execute(" ".join(stages), copy.deepcopy(document))


def optimization_report(before, after):
    """
    Compares two documents. Lengths are in mm; 'paths' counts pen-down strokes.
    """
    px_per_mm = vpype.convert_length("1mm")

    def stats(doc):
        travel = doc.pen_up_length()
        if isinstance(travel, tuple):  # some vpype versions return (total, mean)
            travel = travel[0]
        return {
            "paths": sum(len(lc) for lc in doc.layers.values()),
            "draw_mm": doc.length() / px_per_mm,
            "travel_mm": travel / px_per_mm,
        }

    b, a = stats(before), stats(after)
    return {"before": b, "after": a}


def split_into_parts(document, max_paths):
    """
    Splits a Document into consecutive parts of at most max_paths paths each, keeping path
    order, layer ids and layer metadata. Parts are made equal in size (12,000 paths with
    max_paths=5000 gives three parts of 4,000). Run it after optimize_document: the sorted
    order then makes each part one region of the sheet. Returns [document] when no split
    is needed or max_paths is falsy.
    """
    order = [(lid, line) for lid in sorted(document.layers) for line in document.layers[lid]]
    if not max_paths or len(order) <= max_paths:
        return [document]
    n = math.ceil(len(order) / int(max_paths))
    size = math.ceil(len(order) / n)
    parts = []
    for start in range(0, len(order), size):
        part = vpype.Document(page_size=document.page_size)
        by_layer = {}
        for lid, line in order[start:start + size]:
            by_layer.setdefault(lid, []).append(line)
        for lid, lines in by_layer.items():
            lc = vpype.LineCollection(lines, metadata=dict(document.layers[lid].metadata))
            part.add(lc, layer_id=lid, with_metadata=True)
        parts.append(part)
    return parts
