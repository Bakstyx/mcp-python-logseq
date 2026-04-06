import os
import re
import time
import hashlib
from pathlib import Path
from dataclasses import dataclass, field
from fastmcp import FastMCP

LOGSEQ_DIR = Path(os.environ.get("LOGSEQ_DIR", "~/logseq-graph")).expanduser()
CACHE_TTL = int(os.environ.get("CACHE_TTL", 300))  # seconds, default 5 min

mcp = FastMCP(name="Logseq-Knowledge-Base")

# ─── Index ────────────────────────────────────────────────────────────────────


@dataclass
class PageEntry:
    name: str
    path: Path
    mtime: float
    content: str
    tags: set[str] = field(default_factory=set)


class LogseqIndex:
    def __init__(self, root: Path):
        self.root = root
        self._index: dict[str, PageEntry] = {}  # stem → PageEntry
        self._last_full_scan: float = 0
        self._result_cache: dict[str, tuple[str, float]] = {}  # key → (result, ts)

    # -- index management ------------------------------------------------------

    def _extract_tags(self, content: str) -> set[str]:
        return set(re.findall(r"#([\w/-]+)", content))

    def _build_entry(self, path: Path) -> PageEntry:
        mtime = path.stat().st_mtime
        content = path.read_text(errors="ignore")
        return PageEntry(
            name=path.stem,
            path=path,
            mtime=mtime,
            content=content,
            tags=self._extract_tags(content),
        )

    def refresh(self, force: bool = False):
        """Incrementally refresh: only re-read files whose mtime changed."""
        now = time.time()

        # Full directory scan every CACHE_TTL to catch new/deleted files
        if force or (now - self._last_full_scan) > CACHE_TTL:
            current_paths = {f.stem: f for f in self.root.rglob("*.md")}

            # Remove deleted pages
            for stem in list(self._index):
                if stem not in current_paths:
                    del self._index[stem]

            # Add new or update changed pages
            for stem, path in current_paths.items():
                mtime = path.stat().st_mtime
                if stem not in self._index or self._index[stem].mtime != mtime:
                    self._index[stem] = self._build_entry(path)

            self._last_full_scan = now
        else:
            # Fast path: only check already-known files for changes
            for stem, entry in list(self._index.items()):
                try:
                    mtime = entry.path.stat().st_mtime
                    if mtime != entry.mtime:
                        self._index[stem] = self._build_entry(entry.path)
                except FileNotFoundError:
                    del self._index[stem]

    # -- result cache ----------------------------------------------------------

    def _cache_key(self, tool: str, **kwargs) -> str:
        raw = tool + str(sorted(kwargs.items()))
        return hashlib.md5(raw.encode()).hexdigest()

    def cached(self, tool: str, fn, ttl: int = CACHE_TTL, **kwargs) -> str:
        key = self._cache_key(tool, **kwargs)
        if key in self._result_cache:
            result, ts = self._result_cache[key]
            if time.time() - ts < ttl:
                return result  # cache hit
        # cache miss — compute and store
        result = fn()
        self._result_cache[key] = (result, time.time())
        return result

    def invalidate_result_cache(self):
        self._result_cache.clear()

    # -- query methods ---------------------------------------------------------

    def search(self, query: str) -> str:
        self.refresh()
        q = query.lower()
        results = []
        for entry in self._index.values():
            if q in entry.content.lower():
                lines = [l for l in entry.content.splitlines() if q in l.lower()]
                results.append(f"## {entry.name}\n" + "\n".join(lines[:5]))
        return "\n\n".join(results) or "No results found."

    def get_page(self, name: str) -> str:
        self.refresh()
        entry = self._index.get(name)
        return entry.content if entry else f"Page '{name}' not found."

    def list_pages(self, folder: str = "pages") -> str:
        self.refresh()
        if folder == "all":
            names = sorted(self._index)
        else:
            target = self.root / folder
            names = sorted(
                e.name for e in self._index.values() if e.path.is_relative_to(target)
            )
        return "\n".join(names)

    def pages_by_tag(self, tag: str) -> str:
        self.refresh()
        t = tag.lower()
        matches = [
            e.name
            for e in self._index.values()
            if any(et.lower() == t for et in e.tags)
        ]
        return "\n".join(sorted(matches)) or f"No pages found with tag #{tag}."

    def journal_range(self, start_date: str, end_date: str) -> str:
        self.refresh()
        results = []
        for entry in sorted(self._index.values(), key=lambda e: e.name):
            stem = entry.name.replace("_", "-")
            if start_date <= stem <= end_date:
                results.append(f"## {stem}\n{entry.content}")
        return "\n\n---\n\n".join(results) or "No journal entries found."

    def consolidate(self, tag: str) -> str:
        self.refresh()
        t = tag.lower()
        pages = [
            f"# {e.name}\n\n{e.content}"
            for e in self._index.values()
            if any(et.lower() == t for et in e.tags)
        ]
        if not pages:
            return f"No content found for project tag #{tag}."
        return f"## Consolidated notes for #{tag}\n\n" + "\n\n---\n\n".join(pages)

    def get_all_tags(self) -> str:
        self.refresh()
        all_tags = set()
        for entry in self._index.values():
            all_tags.update(entry.tags)
        if not all_tags:
            return "No tags found in the knowledge base."
        return "\n".join(sorted(all_tags))


# Single shared index instance
index = LogseqIndex(LOGSEQ_DIR)

# ─── Tools ────────────────────────────────────────────────────────────────────


@mcp.tool
def search_notes(query: str) -> str:
    """Full-text search across all Logseq pages."""
    return index.cached("search", lambda: index.search(query), query=query)


@mcp.tool
def get_page(page_name: str) -> str:
    """Read a specific Logseq page by name."""
    # Short TTL — pages are read often and change individually
    return index.cached(
        "get_page", lambda: index.get_page(page_name), ttl=60, page_name=page_name
    )


@mcp.tool
def list_pages(folder: str = "pages") -> str:
    """List all pages in a folder (pages, journals, or all)."""
    return index.cached("list_pages", lambda: index.list_pages(folder), folder=folder)


@mcp.tool
def get_pages_by_tag(tag: str) -> str:
    """Find all pages that contain a specific #tag."""
    return index.cached("pages_by_tag", lambda: index.pages_by_tag(tag), tag=tag)


@mcp.tool
def get_journal_range(start_date: str, end_date: str) -> str:
    """Read journal entries between two dates (YYYY-MM-DD format)."""
    return index.cached(
        "journals",
        lambda: index.journal_range(start_date, end_date),
        start=start_date,
        end=end_date,
    )


@mcp.tool
def consolidate_project(project_tag: str) -> str:
    """Gather all notes tagged with a project tag into one consolidated view."""
    # Longer TTL — expensive operation, changes infrequently
    return index.cached(
        "consolidate", lambda: index.consolidate(project_tag), ttl=600, tag=project_tag
    )


@mcp.tool
def get_all_tags() -> str:
    """Get a list of all tags used in the knowledge base."""
    return index.cached("all_tags", lambda: index.get_all_tags())


@mcp.tool
def refresh_index() -> str:
    """Force a full re-scan of the Logseq graph. Use after bulk edits."""
    index.refresh(force=True)
    index.invalidate_result_cache()
    return f"Index refreshed. {len(index._index)} pages loaded."


if __name__ == "__main__":
    mcp.run(transport="stdio")