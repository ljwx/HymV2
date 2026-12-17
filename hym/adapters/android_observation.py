"""纯解析逻辑，统一 Android 前台信息、Poco 树与系统 XML 树，无设备读写。"""
from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any
from xml.etree import ElementTree

from hym.core.models import ActivityInfo, Rect, UiNode

_ACTIVITY_COMPONENT = re.compile(
    r"(?P<package>[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)/(?P<activity>\.?[A-Za-z0-9_.$]+)"
)
POCO_SERVICE_PACKAGE = "com.netease.open.pocoservice"
_PIXEL_BOUNDS = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def parse_resumed_activity(raw: Any) -> ActivityInfo | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    for line in str(raw).splitlines():
        if "topResumedActivity" not in line and "mResumedActivity" not in line:
            continue
        match = _ACTIVITY_COMPONENT.search(line)
        if match is None:
            continue
        package_name = match.group("package")
        if package_name == POCO_SERVICE_PACKAGE:
            continue
        activity_name = match.group("activity")
        if activity_name.startswith("."):
            activity_name = activity_name[1:]
        return ActivityInfo(package_name, activity_name)
    return None


def parse_poco_tree(root: Any) -> list[UiNode]:
    """把 Poco 树转换为可序列化的扁平节点。"""

    if not isinstance(root, Mapping):
        return []

    nodes: list[UiNode] = []

    def visit(raw_node: Mapping[str, Any], path: str, parent_id: str | None) -> None:
        payload = raw_node.get("payload")
        attributes = _json_safe(payload if isinstance(payload, Mapping) else {})
        position = _pair(attributes.get("pos"))
        size = _pair(attributes.get("size"))
        bounds = _bounds_from_center(position, size)
        name = _text(attributes.get("name") or raw_node.get("name"))
        resource_id = _text(attributes.get("resourceId"))
        if resource_id is None and name and ":id/" in name:
            resource_id = name

        # 节点路径同时充当稳定的父子关系标识。
        nodes.append(
            UiNode(
                node_id=path,
                parent_id=parent_id,
                class_name=_text(attributes.get("type")),
                resource_id=resource_id,
                text=_text(attributes.get("text")),
                description=_text(attributes.get("desc")),
                bounds=bounds,
                clickable=_first_bool(attributes.get("clickable"), attributes.get("touchable")),
                enabled=_optional_bool(attributes.get("enabled")),
                selected=_optional_bool(attributes.get("selected")),
                visible=_optional_bool(attributes.get("visible")),
                attributes=attributes,
            )
        )

        children = raw_node.get("children")
        if not isinstance(children, list):
            return
        for index, child in enumerate(children):
            if isinstance(child, Mapping):
                visit(child, f"{path}/{index}", path)

    visit(root, "0", None)
    return nodes


def parse_accessibility_tree(
    raw: Any,
    screen_size: tuple[int, int],
) -> list[UiNode]:
    """转换 Android 原生 UIAutomator XML，供 WebView 等页面按需使用。"""

    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    xml = str(raw)
    start = xml.find("<?xml")
    if start < 0:
        raise ValueError("原生 UI 树没有返回 XML")
    root = ElementTree.fromstring(xml[start:])
    width, height = screen_size
    nodes: list[UiNode] = []

    def visit(element: ElementTree.Element, path: str, parent_id: str | None) -> None:
        attributes = dict(element.attrib)
        nodes.append(
            UiNode(
                node_id=path,
                parent_id=parent_id,
                class_name=_empty_to_none(attributes.get("class")),
                resource_id=_empty_to_none(attributes.get("resource-id")),
                text=_empty_to_none(attributes.get("text")),
                description=_empty_to_none(attributes.get("content-desc")),
                bounds=_bounds_from_pixels(attributes.get("bounds"), width, height),
                clickable=_xml_bool(attributes.get("clickable")),
                enabled=_xml_bool(attributes.get("enabled")),
                selected=_xml_bool(attributes.get("selected")),
                visible=_xml_bool(attributes.get("visible-to-user")),
                attributes=attributes,
            )
        )
        for index, child in enumerate(element):
            visit(child, f"{path}/{index}", path)

    visit(root, "0", None)
    return nodes


def _bounds_from_pixels(value: str | None, width: int, height: int) -> Rect | None:
    if not value or width <= 0 or height <= 0:
        return None
    match = _PIXEL_BOUNDS.fullmatch(value)
    if match is None:
        return None
    left, top, right, bottom = (int(item) for item in match.groups())
    left = min(width, max(0, left)) / width
    right = min(width, max(0, right)) / width
    top = min(height, max(0, top)) / height
    bottom = min(height, max(0, bottom)) / height
    if left >= right or top >= bottom:
        return None
    return Rect(left, top, right, bottom)


def _empty_to_none(value: str | None) -> str | None:
    return value if value else None


def _xml_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    return value.lower() == "true"


def _bounds_from_center(position: tuple[float, float] | None, size: tuple[float, float] | None) -> Rect | None:
    if position is None or size is None:
        return None
    x, y = position
    width, height = size
    left = max(0.0, x - width / 2)
    top = max(0.0, y - height / 2)
    right = min(1.0, x + width / 2)
    bottom = min(1.0, y + height / 2)
    if left >= right or top >= bottom:
        return None
    return Rect(left, top, right, bottom)


def _pair(value: Any) -> tuple[float, float] | None:
    if not isinstance(value, (tuple, list)) or len(value) != 2:
        return None
    try:
        return float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _first_bool(*values: Any) -> bool | None:
    """保留明确的 False，避免布尔值被 or 表达式吞掉。"""

    for value in values:
        if isinstance(value, bool):
            return value
    return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_safe(item) for item in value]
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)
