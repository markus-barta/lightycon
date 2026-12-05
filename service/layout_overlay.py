"""Pure Hue TV placement and library-stage handlers; never a bridge write.

Adapters supply a complete validated DEVICE Layout in front-view device-bounds
space. Never feed an already overlaid path back as that device layout. The
library owner stores only OverlayEdit.overlay at layout_overlays[light], removes
it on reset, and publishes edit.layout only AFTER its durable transaction. It
must re-run stage_layout_write against the latest committed revision/effective
layout after rebase and immediately before commit. No file I/O lives here.
"""

from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
import math
import re

from .adapters.base import AdapterError, Layout, canonical_bytes, require_fits, revision
from .house import MAX_REVISION, check_expect, number, request


def _channel(value):
    return (isinstance(value, str) and re.fullmatch(r"channel:(?:0|[1-9][0-9]{0,2})", value)
            and int(value[8:]) <= 255)


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _position(value):
    # Published positions alone are rounded; distance calculations are not.
    rounded = Decimal(value).quantize(Decimal("0.0001"), rounding=ROUND_HALF_EVEN)
    return float(rounded % 1) if rounded % 1 else 0


def _project(point, start, end):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length2 = dx * dx + dy * dy
    t = max(0, min(1, ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length2)) if length2 else 0
    nearest = (start[0] + t * dx, start[1] + t * dy)
    return math.hypot(point[0] - nearest[0], point[1] - nearest[1]), t


def tv_path(geometry, path):
    """Apply tv-strip-v1 to published coordinates, preserving bounds and aspect.

    This is the single tv-strip-v1 implementation, including for Hue adapters.
    Bottom points project onto the closing bottom stretch; outer points project
    onto the physical three-sided strip. Distance ties use earliest perimeter
    position. Coincident vertices contribute zero distance, never angular rank.
    """
    if (not isinstance(geometry, dict) or geometry.get("type") != "hue-area"
            or not isinstance(path, dict) or path.get("rule") != "tv-strip-v1"
            or path.get("coordinate_space") != "normalized-device"
            or not number(path.get("aspect"), .0001, 65535)):
        raise AdapterError("unsupported")
    result = deepcopy(path)
    points = result.get("points")
    if not isinstance(points, list) or not 1 <= len(points) <= 256:
        raise AdapterError("unsupported")
    by_id, roles = {}, {}
    for point in points:
        if (not isinstance(point, dict) or not _channel(point.get("id")) or point["id"] in by_id
                or not number(point.get("x"), 0, 1) or not number(point.get("y"), 0, 1)):
            raise AdapterError("unsupported")
        by_id[point["id"]] = point
    for element in geometry.get("elements", []):
        if element.get("path_role") not in ("strip", "bottom", "outer"):
            raise AdapterError("unsupported")
        for point in element.get("points", []):
            if point not in by_id or point in roles:
                raise AdapterError("unsupported")
            roles[point] = element["path_role"]
    order = geometry.get("strip_order")
    if (roles.keys() != by_id.keys() or not isinstance(order, list) or len(order) < 2
            or any(not _channel(point) for point in order) or len(order) != len(set(order))
            or set(order) != {point for point, role in roles.items() if role == "strip"}):
        raise AdapterError("unsupported")
    aspect = result["aspect"]
    coordinates = {key: (point["x"] * aspect, point["y"]) for key, point in by_id.items()}
    vertices = [coordinates[point] for point in order]
    cumulative = [0]
    for start, end in zip(vertices, vertices[1:]):
        cumulative.append(cumulative[-1] + math.hypot(end[0] - start[0], end[1] - start[1]))
    bottom = math.hypot(vertices[0][0] - vertices[-1][0], vertices[0][1] - vertices[-1][1])
    perimeter = cumulative[-1] + bottom
    if not math.isfinite(perimeter) or perimeter <= 0:
        raise AdapterError("unsupported")
    strip_positions = dict(zip(order, cumulative))
    for key, point in by_id.items():
        if roles[key] == "strip":
            distance = strip_positions[key]
        elif roles[key] == "bottom":
            _, t = _project(coordinates[key], vertices[-1], vertices[0])
            distance = cumulative[-1] + t * bottom
        else:
            candidates = []
            for index, (start, end) in enumerate(zip(vertices, vertices[1:])):
                error, t = _project(coordinates[key], start, end)
                distance = cumulative[index] + t * (cumulative[index + 1] - cumulative[index])
                candidates.append((error, distance))
            distance = min(candidates)[1]
        point["position"] = _position(distance / perimeter)
    result["points"].sort(key=lambda point: (point["position"], int(point["id"][8:])))
    return result


def _device(device):
    if (device.status not in ("ready", "stale") or device.geometry is None or device.path is None
            or device.revision is None):
        raise AdapterError("unsupported")
    if any(point.get("placed") != "device" or "device" in point for point in device.path.get("points", [])):
        raise AdapterError("unsupported")
    # Device geometry's closed-union/vendor validation belongs to the adapter.
    # Check the membership/backbone/coordinates this module actually depends on.
    tv_path(device.geometry, device.path)


def _points(points, known):
    if not isinstance(points, list) or len(points) > 256:
        raise AdapterError("bad-request")
    seen = set()
    for point in points:
        if (not isinstance(point, dict) or point.keys() != {"point", "x", "y"}
                or not _channel(point["point"]) or point["point"] not in known or point["point"] in seen
                or not number(point["x"], 0, 1) or not number(point["y"], 0, 1)):
            raise AdapterError("bad-request")
        seen.add(point["point"])
    return sorted(deepcopy(points), key=lambda point: int(point["point"][8:]))


def membership_revision(geometry):
    """Pin point ownership, including local-index reassignment, not placement.

    Names, coordinates, aspect and path positions may drift without losing owner
    coordinates. Physical channel membership must never silently be reassigned.
    Inputs are the adapter's validated, numerically ordered geometry arrays.
    """
    return revision(dict(
        elements=[dict(id=e["id"], points=e["points"]) for e in geometry["elements"]],
        channels=[dict(id=c["id"], element=c["element"], members=c["members"])
                  for c in geometry["channels"]]))


def compose_layout(device, overlay=None, *, light="area"):
    """Passive projection. Obsolete restored overlays make spatial data invalid.

    Both geometry and every device coordinate remain unchanged; owner coordinates
    round-trip exactly. A valid stale device layout stays stale with its reason.
    """
    if device.status not in ("ready", "stale") or device.geometry is None:
        return deepcopy(device)
    try:
        _device(device)
        known = {point["id"] for point in device.path["points"]}
        if overlay is not None:
            if (not isinstance(overlay, dict) or overlay.keys() != {"base_geometry", "points"}
                    or overlay["base_geometry"] != membership_revision(device.geometry)):
                raise AdapterError("unsupported")
            placements = _points(overlay["points"], known)
        else:
            placements = []
        changes = {point["point"]: point for point in placements}
        path = deepcopy(device.path)
        for point in path["points"]:
            placement = changes.get(point["id"])
            if placement is not None:
                point["device"] = dict(x=point["x"], y=point["y"])
                point.update(x=placement["x"], y=placement["y"], placed="owner")
            else:
                point["placed"] = "device"
                point.pop("device", None)
        path = tv_path(device.geometry, path)
        geometry = deepcopy(device.geometry)
        result = Layout(device.status, device.observed_at, revision(dict(geometry=geometry, path=path)),
                        device.reason, geometry, path)
        require_fits(result.envelope(light))
        return result
    except AdapterError as error:
        return Layout("unavailable", reason="size-limit" if error.word == "size-limit" else "invalid-layout")


@dataclass(frozen=True)
class OverlayEdit:
    base_revision: int
    base_layout_revision: str
    light: str
    overlay: dict | None
    layout: Layout


def stage_layout_write(body, *, config, library_revision, device, overlay=None):
    # Listed-only policy precedes even malformed addressed control bodies.
    if config.listed_only:
        raise AdapterError("listed-only")
    body = request(body, ("light", "base_revision"), ("points", "reset", "expect"), limit=16384)
    if body["light"] != config.light:
        raise AdapterError("bad-request")
    check_expect(body, library_revision)
    if (library_revision == MAX_REVISION or not _digest(body["base_revision"])
            or ("points" in body) == ("reset" in body)
            or "reset" in body and body["reset"] is not True):
        raise AdapterError("bad-request")
    if config.adapter != "hue":
        raise AdapterError("unsupported")
    # A configured HA area may edit its separately supplied inactive direct
    # layout. HA-derived geometry is never accepted as that direct base.
    _device(device)
    effective = compose_layout(device, overlay, light=config.light)
    # An invalid overlay has no public effective revision. Explicit Reset uses
    # the current validated device revision as its repair base; it still obeys
    # expect and never accepts an arbitrary or obsolete base token.
    if effective.reason == "invalid-layout" and body.get("reset") is True:
        effective = compose_layout(device, light=config.light)
    if effective.status == "unavailable":
        raise AdapterError("unsupported")
    if body["base_revision"] != effective.revision:
        raise AdapterError("stale")
    points = _points(body.get("points", []), {point["id"] for point in device.path["points"]})
    candidate = dict(base_geometry=membership_revision(device.geometry), points=points) if points else None
    layout = compose_layout(device, candidate, light=config.light)
    if layout.status == "unavailable":
        raise AdapterError("size-limit" if layout.reason == "size-limit" else "unsupported")
    # A transform that becomes degenerate is rejected, never silently clamped.
    if len(canonical_bytes(dict(contract_version=3, expect=MAX_REVISION, light=config.light,
                                base_revision=layout.revision, points=points))) > 16384:
        raise AdapterError("size-limit")
    return OverlayEdit(library_revision, effective.revision, config.light, candidate, layout)


class ControllerLayouts:
    """API binding to the shared overlay implementation and committed view."""
    def read(self, api, light, at):
        entry = api.registry.get(light)
        device = entry.adapter.read_layout(at=at)
        if entry.adapter.config.adapter != "hue":
            return device
        return compose_layout(device, api._view()["layout_overlays"].get(light), light=light)

    def stage(self, api, value, candidate, at):
        light = value["light"]
        adapter = api.registry.get(light).adapter
        edit = stage_layout_write(value, config=adapter.config,
            library_revision=candidate["library_revision"], device=adapter.read_layout(at=at),
            overlay=candidate["layout_overlays"].get(light))
        if edit.overlay is None:
            candidate["layout_overlays"].pop(light, None)
        else:
            candidate["layout_overlays"][light] = edit.overlay
