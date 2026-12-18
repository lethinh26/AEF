from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "docs" / "site"
PUBLIC = {"index.html", "site.css", "factory.svg", "guide.html", "guide.css"}


class Page(HTMLParser):
    def __init__(self, name: str):
        super().__init__()
        self.ids = set()
        self.references = set()
        self.links = []
        self.feed((SITE / name).read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        for key, value in attrs:
            if key == "id":
                if not value or value in self.ids:
                    raise SystemExit(f"Invalid or duplicate ID: {value}")
                self.ids.add(value)
            if key in ("href", "src"):
                self.links.append(value)
            if key in ("for", "aria-labelledby", "aria-describedby", "aria-controls"):
                self.references.update((value or "").split() or [""])


if SITE.resolve() != SITE or {path.name for path in SITE.iterdir()} != PUBLIC:
    raise SystemExit("Only reviewed site files may be published")
for name in PUBLIC:
    path = SITE / name
    if not path.is_file() or path.is_symlink():
        raise SystemExit(f"Expected regular file: {name}")

pages = {name: Page(name) for name in PUBLIC if name.endswith(".html")}
for name, page in pages.items():
    if missing := page.references - page.ids:
        raise SystemExit(f"{name}: missing accessibility targets {sorted(missing)}")
    for link in page.links:
        target = urlsplit(link or "")
        if target.scheme == "https" and target.netloc:
            continue
        destination = target.path or name
        if not link or target.scheme or target.netloc or destination not in PUBLIC:
            raise SystemExit(f"{name}: broken path {link}")
        if target.fragment and (
            destination not in pages or target.fragment not in pages[destination].ids
        ):
            raise SystemExit(f"{name}: missing anchor {link}")
print(f"Checked {len(pages)} pages and {len(PUBLIC)} public files")
