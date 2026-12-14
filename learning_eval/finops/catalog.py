"""Publish synthetic questions and reference calculations, never raw experiment records."""
from argparse import ArgumentParser
from html import escape
from pathlib import Path
from .suite75 import NAMES, SUITE
from .suite75_book import explain
from .suite75_score import expected, bill_values


def pages():
    docs = ["# 75 张合成工单 · 13 类调查任务", "",
            "每张工单附独立的参考计算与预期判断。unknown 表示需要补证。这里不包含模型回复或本机运行数据。", ""]
    body = ["<!doctype html><html lang=zh-CN><meta charset=utf-8>",
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            "<title>FinOps · 75 张合成工单</title>",
            '<link rel="stylesheet" href="/static/desk.css"><main>',
            '<p><a href="/">返回工作台</a></p><h1>75 张合成工单</h1>',
            "<p>展开工单查看业务条件、参考计算与预期判断。这里展示合成题库，不含模型运行记录。</p>"]
    for family, label in NAMES.items():
        docs.extend(["## " + label, "", "| 工单 | 原始数据与判定依据 | 期望分类 |","| --- | --- | --- |"])
        body.append("<h2>" + escape(label) + "</h2>")
        for case in (c for c in SUITE if c.family == family):
            a, b = bill_values(case)
            facts = f"{case.field} 分摊 {a} → {b} USD。{explain(case)}"
            target = expected(case)
            docs.append(f"| {case.name} | {facts} | {target} |")
            body.extend([f"<details><summary>{escape(case.name)} · {escape(label)}</summary>",
                         f"<p>{escape(case.question)}</p><p>{escape(facts)}</p>",
                         f"<p>预期判断 · {escape(target)}</p></details>"])
        docs.append("")
    body.append("</main></html>")
    root = Path(__file__).resolve().parents[2]
    return {root/"docs/cases.md": "\n".join(docs),
            root/"learning_eval/reports/finops-ui/index.html": "\n".join(body)+"\n"}


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--check",action="store_true")
    args = parser.parse_args()
    for path, content in pages().items():
        if args.check:
            if path.read_text(encoding="utf8") != content:
                raise SystemExit(f"Catalog out of date: {path.name}")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf8", newline="\n")
    print("75 synthetic examples verified")
