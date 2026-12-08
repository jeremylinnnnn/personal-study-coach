#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
personal-study-coach 毫秒级输出硬审查器（零第三方依赖）

在不明显增加回答延迟（< 5ms）的前提下，用确定性正则与文件系统校验拦截高频违规：
1. 反 AI 腔禁词与空转模板句式、感叹号过密
2. 出题模式（--mode exercise）防提前剧透答案
3. 预习模式（--mode preview）防篇幅失控倾倒整章
4. 本地引用路径真实性核查（--workspace 指定时，拦截编造的本地文件路径）
5. 未完成占位符（TODO/待填）与常见密钥泄露拦截
6. Markdown 代码块闭合与空标题检查

用法：
  python3 scripts/lint_output.py --mode explain draft.md
  python3 scripts/lint_output.py --mode exercise --workspace /path/to/course draft.md
  cat draft.md | python3 scripts/lint_output.py --mode preview -
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote

# 与 assets/kit/check.py 及 references/quality-gate.md 保持同源词表
BANNED_PHRASES = [
    "综上所述", "总而言之", "总的来说", "值得注意的是", "不难发现",
    "众所周知", "显而易见", "毋庸置疑", "让我们一起", "接下来我们将",
    "深入探讨", "全面解析", "赋能", "助力", "干货", "宝典",
    "一文读懂", "希望对你有帮助",
]

BANNED_REGEXES: List[Tuple[str, re.Pattern]] = [
    ("空转背景句", re.compile(r"(在当今.{0,14}的背景下|随着.{0,14}的不断发展)")),
    ("空转结尾升华", re.compile(r"(这就是学习的意义|掌握这些[，,]你就能游刃有余|通过本[章节]的学习[，,]我们了解了.{0,24}的重要性)")),
    ("模板式开头", re.compile(r"^#{1,4}\s*你有没有想过|^\s*你有没有想过", re.M)),
]

# 出题模式下禁止提前剧透答案的标题或标签
ANSWER_LEAK_RE = re.compile(
    r"(?m)(?:^#{1,6}\s*|^\s*[*_【\[]*)(?:参考答案|标准答案|答案解析|完整解答|答案与解析|Answer\s*Key|Solution)\b"
)

# 占位符与疑似密钥泄露
PLACEHOLDER_RE = re.compile(r"(\[待填[^\]]*\]|\[TODO[^\]]*\]|\bTBD\b|\bFIXME\b)")
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|Bearer\s+[A-Za-z0-9._\-]{20,}|AKIA[0-9A-Z]{16})"
)

# 提取 Markdown 链接与 file:// 链接
MD_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)\s]+)\)")


def strip_code_blocks(text: str) -> str:
    """移除围栏代码块与行内反引号代码内容（保留行数），避免代码或反引号示例误触发中文文风规则。"""
    out_lines: List[str] = []
    in_fence = False
    for line in text.splitlines():
        if re.match(r"^\s*(```|~~~)", line):
            in_fence = not in_fence
            out_lines.append("")
            continue
        if in_fence:
            out_lines.append("")
        else:
            cleaned = re.sub(r"`[^`\n]+`", lambda m: " " * len(m.group(0)), line)
            out_lines.append(cleaned)
    return "\n".join(out_lines)


def line_no_at(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def lint_text(
    text: str,
    mode: str = "explain",
    workspace: Optional[Path] = None,
    allow_answers: bool = False,
    max_preview_chars: int = 2400,
) -> Dict[str, object]:
    t0 = time.perf_counter()
    issues: List[Dict[str, object]] = []
    prose = strip_code_blocks(text)
    lines = text.splitlines()

    def add(severity: str, rule: str, line: int, detail: str) -> None:
        issues.append({"severity": severity, "rule": rule, "line": line, "detail": detail})

    # 1. 反 AI 腔禁用词（精确扫描正文）
    for phrase in BANNED_PHRASES:
        for m in re.finditer(re.escape(phrase), prose):
            add("error", "anti-ai-phrase", line_no_at(prose, m.start()), f"命中禁用 AI 腔词「{phrase}」，请直接删改")

    for label, pat in BANNED_REGEXES:
        for m in pat.finditer(prose):
            add("error", "anti-ai-pattern", line_no_at(prose, m.start()), f"命中{label}「{m.group(0)[:24]}」")

    # 感叹号密度检查（每 800 字超过 3 个中文/英文感叹号提示）
    excl_count = prose.count("！") + prose.count("!")
    prose_len = len(re.sub(r"\s+", "", prose))
    max_excl = max(3, (prose_len // 800 + 1) * 2)
    if excl_count > max_excl:
        add("warn", "exclamation-density", 1, f"正文感叹号共 {excl_count} 个（建议 <= {max_excl}），请收住情绪化标点")

    # 2. 出题模式防提前剧透答案
    if mode == "exercise" and not allow_answers:
        for m in ANSWER_LEAK_RE.finditer(prose):
            add("error", "answer-leak", line_no_at(prose, m.start()), f"出题模式下提前出现「{m.group(0).strip()}」，请先留作答空间")

    # 3. 预习模式防倾倒整章
    if mode == "preview":
        if prose_len > max_preview_chars:
            add("warn", "preview-too-long", 1, f"预习导学正文约 {prose_len} 字（超过轻量阈值 {max_preview_chars} 字），建议精简推导")
        if not re.search(r"(带着.{0,8}问题|思考题|小测|自测|\?|？)", prose):
            add("warn", "preview-missing-questions", 1, "预习导学未检测到带去听课的问题或轻量小测")

    # 4. 本地引用路径真实性核查
    for m in MD_LINK_RE.finditer(prose):
        target = m.group(1).strip()
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        clean_target = unquote(target.split("#", 1)[0])
        if not clean_target:
            continue
        lineno = line_no_at(prose, m.start())
        if clean_target.startswith("file://"):
            p = Path(clean_target[len("file://"):])
            if not p.exists():
                add("error", "broken-local-link", lineno, f"引用的本地路径不存在：{p}")
        elif workspace is not None:
            p = (workspace / clean_target).resolve()
            if not p.exists():
                add("error", "broken-relative-link", lineno, f"相对路径在工作区中不存在：{clean_target}")

    # 5. 占位符与敏感凭据拦截
    for m in PLACEHOLDER_RE.finditer(prose):
        add("error", "placeholder-leftover", line_no_at(prose, m.start()), f"残留未完成占位符「{m.group(0)}」")

    for m in SECRET_RE.finditer(text):
        add("error", "secret-leak", line_no_at(text, m.start()), "疑似包含未脱敏 API Key / Token，请立刻脱敏")

    # 6. Markdown 结构完整性（代码块闭合 + 空标题）
    fence_count = sum(1 for ln in lines if re.match(r"^\s*(```|~~~)", ln))
    if fence_count % 2 != 0:
        add("error", "unclosed-fence", len(lines), "存在未闭合的代码块围栏（``` 或 ~~~）")

    for idx, ln in enumerate(lines, 1):
        if re.match(r"^\s*#{1,6}\s*$", ln):
            add("error", "empty-heading", idx, "存在空标题行")

    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
    errors = [x for x in issues if x["severity"] == "error"]
    warns = [x for x in issues if x["severity"] == "warn"]
    return {
        "passed": len(errors) == 0,
        "mode": mode,
        "elapsed_ms": elapsed_ms,
        "error_count": len(errors),
        "warn_count": len(warns),
        "issues": issues,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="personal-study-coach 毫秒级输出硬审查器")
    p.add_argument("target", help="待检查的 Markdown/文本文件路径；传 - 从 stdin 读取")
    p.add_argument(
        "--mode",
        choices=["explain", "exercise", "preview", "notes", "kit"],
        default="explain",
        help="当前输出场景（默认 explain）",
    )
    p.add_argument("--workspace", default="", help="可选：学习工作区根目录，用于核验相对路径引用")
    p.add_argument("--allow-answers", action="store_true", help="exercise 模式下允许包含答案（用户明确要求时）")
    p.add_argument("--max-preview-chars", type=int, default=2400)
    p.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = p.parse_args()

    if args.target == "-":
        text = sys.stdin.read()
    else:
        path = Path(args.target)
        if not path.exists():
            raise SystemExit(f"错误：找不到待检文件 {path}")
        text = path.read_text(encoding="utf-8")

    ws = Path(args.workspace).resolve() if args.workspace else None
    result = lint_text(
        text=text,
        mode=args.mode,
        workspace=ws,
        allow_answers=args.allow_answers,
        max_preview_chars=args.max_preview_chars,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if result["passed"] else "FAIL"
        print(
            f"[{status}] mode={result['mode']} | errors={result['error_count']} "
            f"| warns={result['warn_count']} | {result['elapsed_ms']} ms"
        )
        for item in result["issues"]:
            tag = "ERR " if item["severity"] == "error" else "WARN"
            print(f"  - [{tag}] L{item['line']} ({item['rule']}): {item['detail']}")

    raise SystemExit(0 if result["passed"] else 1)


if __name__ == "__main__":
    main()
