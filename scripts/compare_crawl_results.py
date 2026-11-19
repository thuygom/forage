#!/usr/bin/env python3
from __future__ import annotations

import argparse
import difflib
import hashlib
import html
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(slots=True)
class CrawlSnapshot:
    label: str
    path: Path
    present: bool
    skipped: bool
    error: str | None
    title: str
    status_code: int | None
    text: str
    normalized_text: str

    @property
    def char_count(self) -> int:
        return len(self.normalized_text)

    @property
    def word_count(self) -> int:
        return len(self.normalized_text.split())

    @property
    def line_count(self) -> int:
        return len(self.normalized_text.splitlines())

    @property
    def sha256_short(self) -> str:
        return hashlib.sha256(self.normalized_text.encode("utf-8")).hexdigest()[:16] if self.normalized_text else ""

    @property
    def ok(self) -> bool:
        return self.present and not self.skipped and not self.error and bool(self.normalized_text)


def compact_text(value: str) -> str:
    value = re.sub(r"\r\n?", "\n", value or "")
    value = re.sub(r"[ \t]+", " ", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip()


def text_to_lines(value: str, *, max_line_chars: int = 120) -> list[str]:
    lines: list[str] = []
    for raw_line in compact_text(value).splitlines():
        line = raw_line.strip()
        if not line:
            lines.append("")
            continue
        while len(line) > max_line_chars:
            split_at = line.rfind(" ", 0, max_line_chars)
            if split_at < 40:
                split_at = max_line_chars
            lines.append(line[:split_at].strip())
            line = line[split_at:].strip()
        lines.append(line)
    return lines


def load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def load_snapshot(label: str, path: Path) -> CrawlSnapshot:
    if not path.exists():
        return CrawlSnapshot(label, path, False, False, "missing result file", "", None, "", "")
    payload = load_json(path)
    skipped = bool(payload.get("skipped"))
    error = payload.get("error") or payload.get("reason")
    title = str(payload.get("title") or "")
    status_code = payload.get("status_code")
    text = str(payload.get("text") or payload.get("snippet") or payload.get("markdown") or "")
    normalized = "\n".join(text_to_lines(text))
    return CrawlSnapshot(
        label=label,
        path=path,
        present=True,
        skipped=skipped,
        error=str(error) if error else None,
        title=title,
        status_code=int(status_code) if isinstance(status_code, int) else None,
        text=text,
        normalized_text=normalized,
    )


def ratio(a: str, b: str) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def write_text_snapshots(snapshots: list[CrawlSnapshot], output_dir: Path) -> None:
    target = output_dir / "normalized-text"
    target.mkdir(parents=True, exist_ok=True)
    for snapshot in snapshots:
        (target / f"{snapshot.label}.txt").write_text(snapshot.normalized_text + "\n", encoding="utf-8")


def unified_diff(a: CrawlSnapshot, b: CrawlSnapshot) -> str:
    return "\n".join(
        difflib.unified_diff(
            a.normalized_text.splitlines(),
            b.normalized_text.splitlines(),
            fromfile=f"{a.label}.txt",
            tofile=f"{b.label}.txt",
            lineterm="",
        )
    )


def write_pairwise_diffs(snapshots: list[CrawlSnapshot], output_dir: Path) -> list[dict[str, Any]]:
    diffs_dir = output_dir / "diffs"
    diffs_dir.mkdir(parents=True, exist_ok=True)
    results: list[dict[str, Any]] = []
    comparable = [snapshot for snapshot in snapshots if snapshot.ok]
    for index, left in enumerate(comparable):
        for right in comparable[index + 1 :]:
            name = f"{left.label}_vs_{right.label}"
            diff_text = unified_diff(left, right)
            diff_path = diffs_dir / f"{name}.diff"
            diff_path.write_text(diff_text + ("\n" if diff_text else ""), encoding="utf-8")
            results.append(
                {
                    "left": left.label,
                    "right": right.label,
                    "similarity": ratio(left.normalized_text, right.normalized_text),
                    "diff_path": diff_path,
                    "diff_line_count": len(diff_text.splitlines()) if diff_text else 0,
                }
            )
    return results


def markdown_table(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    header = rows[0]
    sep = ["---"] * len(header)
    body = rows[1:]
    return "\n".join(
        [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(sep) + " |",
            *["| " + " | ".join(row) + " |" for row in body],
        ]
    )


def build_markdown_report(url: str, snapshots: list[CrawlSnapshot], pairwise: list[dict[str, Any]], output_dir: Path) -> str:
    rows = [["type", "status", "title", "chars", "words", "lines", "sha256", "file"]]
    for item in snapshots:
        status = "ok" if item.ok else "skipped" if item.skipped else "error"
        if item.status_code:
            status += f" ({item.status_code})"
        rows.append(
            [
                item.label,
                status,
                html.escape(item.title or "-"),
                str(item.char_count),
                str(item.word_count),
                str(item.line_count),
                item.sha256_short or "-",
                item.path.name,
            ]
        )

    sim_rows = [["left", "right", "similarity", "diff lines", "diff file"]]
    for item in pairwise:
        sim_rows.append(
            [
                item["left"],
                item["right"],
                f"{item['similarity']:.3f}",
                str(item["diff_line_count"]),
                str(Path(item["diff_path"]).relative_to(output_dir)),
            ]
        )

    report = [
        "# Crawl Type Diff Report",
        "",
        f"- URL: `{url}`",
        f"- Output directory: `{output_dir}`",
        "",
        "## Result Summary",
        "",
        markdown_table(rows),
        "",
        "## Pairwise Similarity",
        "",
        markdown_table(sim_rows) if pairwise else "No comparable pair was available.",
        "",
        "## Notes",
        "",
        "- `static` and `browser_playwright` are local-direct crawler results.",
        "- `managed_firecrawl` is a managed remote crawler result; target-site throttling is delegated to Firecrawl.",
        "- Full normalized texts are stored under `normalized-text/`.",
        "- Unified diffs are stored under `diffs/`.",
        "",
    ]

    for item in pairwise:
        diff_path = Path(item["diff_path"])
        diff_text = diff_path.read_text(encoding="utf-8")
        excerpt = "\n".join(diff_text.splitlines()[:160])
        report.extend(
            [
                f"<details><summary>{item['left']} vs {item['right']} diff excerpt</summary>",
                "",
                "```diff",
                excerpt,
                "```",
                "",
                "</details>",
                "",
            ]
        )
    return "\n".join(report)


def write_html_report(url: str, snapshots: list[CrawlSnapshot], pairwise: list[dict[str, Any]], output_dir: Path) -> None:
    diff_sections: list[str] = []
    html_diff = difflib.HtmlDiff(wrapcolumn=110)
    lookup = {item.label: item for item in snapshots}
    for item in pairwise:
        left = lookup[item["left"]]
        right = lookup[item["right"]]
        table = html_diff.make_table(
            left.normalized_text.splitlines(),
            right.normalized_text.splitlines(),
            fromdesc=left.label,
            todesc=right.label,
            context=True,
            numlines=3,
        )
        diff_sections.append(f"<section><h2>{left.label} vs {right.label}</h2>{table}</section>")

    summary_rows = []
    for item in snapshots:
        status = "ok" if item.ok else "skipped" if item.skipped else "error"
        summary_rows.append(
            "<tr>"
            f"<td>{html.escape(item.label)}</td>"
            f"<td>{html.escape(status)}</td>"
            f"<td>{html.escape(item.title or '-')}</td>"
            f"<td>{item.status_code or ''}</td>"
            f"<td>{item.char_count}</td>"
            f"<td>{item.word_count}</td>"
            f"<td>{item.line_count}</td>"
            f"<td><code>{item.sha256_short or '-'}</code></td>"
            "</tr>"
        )

    similarity_rows = []
    for item in pairwise:
        similarity_rows.append(
            "<tr>"
            f"<td>{html.escape(item['left'])}</td>"
            f"<td>{html.escape(item['right'])}</td>"
            f"<td>{item['similarity']:.3f}</td>"
            f"<td>{item['diff_line_count']}</td>"
            "</tr>"
        )

    document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>Crawl Type Diff Report</title>
  <style>
    body {{ font-family: system-ui, sans-serif; margin: 32px; color: #222; }}
    h1, h2 {{ line-height: 1.2; }}
    table {{ border-collapse: collapse; width: 100%; margin: 16px 0 28px; }}
    th, td {{ border: 1px solid #ddd; padding: 8px; vertical-align: top; }}
    th {{ background: #f5f5f5; text-align: left; }}
    .diff_header {{ background: #f5f5f5; }}
    .diff_add {{ background: #e8f7e8; }}
    .diff_chg {{ background: #fff4cc; }}
    .diff_sub {{ background: #ffe8e8; }}
    code {{ background: #f5f5f5; padding: 1px 4px; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>Crawl Type Diff Report</h1>
  <p><strong>URL:</strong> <code>{html.escape(url)}</code></p>
  <h2>Result Summary</h2>
  <table>
    <thead><tr><th>Type</th><th>Status</th><th>Title</th><th>HTTP</th><th>Chars</th><th>Words</th><th>Lines</th><th>SHA256</th></tr></thead>
    <tbody>{''.join(summary_rows)}</tbody>
  </table>
  <h2>Pairwise Similarity</h2>
  <table>
    <thead><tr><th>Left</th><th>Right</th><th>Similarity</th><th>Diff lines</th></tr></thead>
    <tbody>{''.join(similarity_rows) or '<tr><td colspan="4">No comparable pair was available.</td></tr>'}</tbody>
  </table>
  {''.join(diff_sections)}
</body>
</html>
"""
    (output_dir / "crawl-diff-report.html").write_text(document, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--url", default="")
    args = parser.parse_args()

    output_dir = args.output_dir.resolve()
    snapshots = [
        load_snapshot("static", output_dir / "static-crawl.json"),
        load_snapshot("browser_playwright", output_dir / "browser-playwright-crawl.json"),
        load_snapshot("managed_firecrawl", output_dir / "managed-firecrawl-crawl.json")
        if (output_dir / "managed-firecrawl-crawl.json").exists()
        else load_snapshot("managed_firecrawl", output_dir / "managed-firecrawl-skipped.json"),
    ]
    write_text_snapshots(snapshots, output_dir)
    pairwise = write_pairwise_diffs(snapshots, output_dir)
    markdown = build_markdown_report(args.url, snapshots, pairwise, output_dir)
    (output_dir / "crawl-diff-report.md").write_text(markdown, encoding="utf-8")
    write_html_report(args.url, snapshots, pairwise, output_dir)
    print(output_dir / "crawl-diff-report.md")
    print(output_dir / "crawl-diff-report.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
