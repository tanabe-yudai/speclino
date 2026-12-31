"""実 Gemini で測る評価のコマンド引数と、レポートの出力。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def parse_args(
    description: str, default_cases: Path, argv: list[str] | None = None
) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--cases", type=Path, default=default_cases)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--model", default=None, help="既定は設定の chat_model（会話と同じ）")
    return parser.parse_args(argv)


def write_report(markdown: str, out: Path | None) -> None:
    """標準出力に書く。`out` があればファイルにも残す。"""
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(markdown, encoding="utf-8")
    sys.stdout.write(markdown)


def table_cell(text: str, limit: int = 80) -> str:
    """Markdown の表の 1 マスに収まる 1 行にする。"""
    one = " ".join(text.split()).replace("|", "\\|")
    return one if len(one) <= limit else one[: limit - 1] + "…"
