"""A tiny, dependency-free HTML tree builder.

Eitaa's public channel pages are regular server-rendered HTML, so a small
tolerant parser is enough to walk the message bubbles.  We deliberately avoid
third-party packages (BeautifulSoup/lxml) so the GitHub Actions cron job can
run with only the Python standard library.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import Dict, Iterator, List, Optional

# HTML elements that never have a closing tag.
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}


class Node:
    """One element (``tag`` is not None) or a text node."""

    __slots__ = ("tag", "attrs", "children", "parent", "text")

    def __init__(self, tag: Optional[str] = None, attrs: Optional[Dict[str, str]] = None,
                 text: str = "", parent: Optional["Node"] = None) -> None:
        self.tag = tag
        self.attrs: Dict[str, str] = attrs or {}
        self.children: List["Node"] = []
        self.parent = parent
        self.text = text

    # -- helpers ---------------------------------------------------------
    @property
    def classes(self) -> List[str]:
        return (self.attrs.get("class") or "").split()

    def has_class(self, name: str) -> bool:
        return name in self.classes

    def get(self, name: str, default: str = "") -> str:
        return self.attrs.get(name, default)

    def iter(self) -> Iterator["Node"]:
        """Depth-first walk including this node and all descendants."""
        yield self
        for child in self.children:
            yield from child.iter()

    def find_all(self, tag: Optional[str] = None, cls: Optional[str] = None) -> List["Node"]:
        out = []
        for node in self.iter():
            if node is self or node.tag is None:
                continue
            if tag is not None and node.tag != tag:
                continue
            if cls is not None and not node.has_class(cls):
                continue
            out.append(node)
        return out

    def find(self, tag: Optional[str] = None, cls: Optional[str] = None) -> Optional["Node"]:
        found = self.find_all(tag=tag, cls=cls)
        return found[0] if found else None

    def text_content(self) -> str:
        parts: List[str] = []
        for node in self.iter():
            if node.tag is None:
                parts.append(node.text)
        return "".join(parts)


class _TreeBuilder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node(tag="#document")
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs) -> None:
        node = Node(tag=tag, attrs={k: (v if v is not None else "") for k, v in attrs},
                    parent=self._stack[-1])
        self._stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs) -> None:
        node = Node(tag=tag, attrs={k: (v if v is not None else "") for k, v in attrs},
                    parent=self._stack[-1])
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        # Close up to the matching open tag; ignore stray closing tags.
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == tag:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if not data:
            return
        node = Node(tag=None, text=data, parent=self._stack[-1])
        self._stack[-1].children.append(node)


def parse_html(html: str) -> Node:
    builder = _TreeBuilder()
    builder.feed(html or "")
    builder.close()
    return builder.root
