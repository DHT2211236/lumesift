"""Settings must stay labelled and described when new controls are added."""
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path


class SettingsHTML(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack, self.nodes = [], []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.nodes.append((tag, attrs, list(self.stack)))
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            self.stack.append((tag, attrs))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def test_advanced_controls_have_unique_ids_and_individual_help():
    html = SettingsHTML()
    html.feed((Path(__file__).parents[1] / "static/index.html").read_text())
    ids = [attrs["id"] for _, attrs, _ in html.nodes if "id" in attrs]
    assert not [key for key, count in Counter(ids).items() if count > 1]
    groups = []
    for tag, attrs, parents in html.nodes:
        if not any(p.get("id") == "advanced-settings" for _, p in parents):
            continue
        if tag == "section" and attrs.get("class") == "settings-group":
            groups.append(attrs["aria-labelledby"])
        assert tag != "details", "No nested advanced sections"
        if tag not in {"input", "select", "textarea", "button"}:
            continue
        if "hidden" in attrs or any("hidden" in p and not p.get("data-settings-modes") for _, p in parents):
            continue
        help_ids = attrs.get("aria-describedby", "").split()
        assert help_ids, attrs
        assert all(key in ids for key in help_ids), attrs
    assert groups == ["settings-files-title", "settings-grouping-title", "settings-results-title",
                      "settings-performance-title", "settings-storage-title", "settings-mode-title"]
